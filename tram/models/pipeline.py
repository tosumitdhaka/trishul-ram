"""Pydantic v2 models for pipeline configuration."""

from __future__ import annotations

import os
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic import BaseModel as PydanticBaseModel

from tram.interfaces.base_sink import SinkCapability


class BaseModel(PydanticBaseModel):
    model_config = {"extra": "forbid"}

# ── Schedule ───────────────────────────────────────────────────────────────


class ScheduleConfig(BaseModel):
    type: Literal["interval", "cron", "stream", "manual"] = "manual"
    # gt=0: APScheduler's IntervalTrigger rejects zero/negative intervals at
    # schedule time; reject them at `tram validate` time instead (review §2.14).
    interval_seconds: int | None = Field(default=None, gt=0)
    cron: str | None = None
    timezone: str | None = None
    misfire_grace_time: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_schedule_params(self) -> ScheduleConfig:
        if self.timezone is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
                raise ValueError(
                    f"invalid schedule timezone {self.timezone!r}: {exc}"
                ) from exc
        if self.type == "interval" and self.interval_seconds is None:
            raise ValueError("interval_seconds required when type=interval")
        if self.type == "cron" and self.cron is None:
            raise ValueError("cron expression required when type=cron")
        if self.type == "cron":
            # Parse with the same CronTrigger the controller schedules with, so
            # a malformed expression fails at validate time, not at runtime
            # (review §2.14).
            from apscheduler.triggers.cron import CronTrigger

            tz = None
            if self.timezone is not None:
                from zoneinfo import ZoneInfo

                tz = ZoneInfo(self.timezone)
            try:
                CronTrigger.from_crontab(self.cron, timezone=tz)
            except ValueError as exc:
                raise ValueError(
                    f"invalid cron expression {self.cron!r}: {exc}"
                ) from exc
        return self


# ── Sources ────────────────────────────────────────────────────────────────


class SFTPSourceConfig(BaseModel):
    type: Literal["sftp"]
    host: str
    port: int = 22
    username: str
    password: str | None = None
    private_key_path: str | None = None
    remote_path: str
    file_pattern: str = "*"
    move_after_read: str | None = None
    delete_after_read: bool = False
    skip_processed: bool = False   # track processed files in DB; skip on re-run
    read_chunk_bytes: int = 0      # 0 = read all at once; >0 = stream in chunks
    # File-done semantics (F.2 part 1). Defaults are all "off" so existing
    # pipelines behave exactly as before; enable per source where the upstream
    # transfer writes files in place (telecom PM dumps).
    file_stability_seconds: int = 0    # >0: read only when size+mtime unchanged across two scans this far apart
    file_min_age_seconds: int = 0      # >0: skip files whose mtime is younger than this (cheap write-in-progress gate)
    file_done_suffix: str | None = None  # e.g. ".done": collect only files ending with this; stripped from filename tokens

    @model_validator(mode="after")
    def check_auth(self) -> SFTPSourceConfig:
        if self.password is None and self.private_key_path is None:
            raise ValueError("Either password or private_key_path must be provided")
        return self


class LocalSourceConfig(BaseModel):
    type: Literal["local"]
    path: str
    file_pattern: str = "*"
    move_after_read: str | None = None
    delete_after_read: bool = False
    recursive: bool = False
    skip_processed: bool = False
    # File-done semantics (F.2 part 1). Defaults are all "off" so existing
    # pipelines behave exactly as before; enable per source where the upstream
    # transfer writes files in place (telecom PM dumps).
    file_stability_seconds: int = 0    # >0: read only when size+mtime unchanged across two scans this far apart
    file_min_age_seconds: int = 0      # >0: skip files whose mtime is younger than this (cheap write-in-progress gate)
    file_done_suffix: str | None = None  # e.g. ".done": collect only files ending with this; stripped from filename tokens
    mmap_chunk_bytes: int | None = Field(default=None, gt=0)  # optional newline-aligned mmap chunking threshold


class RestSourceConfig(BaseModel):
    type: Literal["rest"]
    url: str
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    body: Any | None = None
    auth_type: Literal["none", "basic", "bearer", "apikey"] = "none"
    username: str | None = None
    password: str | None = None
    token: str | None = None
    api_key: str | None = None
    api_key_header: str = "X-API-Key"
    timeout: int = 30
    response_path: str | None = None
    paginate: bool = False
    page_param: str = "offset"
    page_size: int = 100
    total_path: str | None = None
    verify_ssl: bool = True


class KafkaSourceConfig(BaseModel):
    type: Literal["kafka"]
    brokers: list[str]
    topic: str | list[str]
    group_id: str | None = None   # None → use pipeline name at runtime
    auto_offset_reset: Literal["latest", "earliest"] = "latest"
    # Default False: the connector commits offsets explicitly, once per poll
    # batch, only after the batch has been handed to / written by the sink —
    # a crash before that commit re-polls the batch (at-least-once). The old
    # default (auto-commit on a ~5s timer) committed offsets for messages that
    # were polled but not yet sink-written, silently losing them on a crash.
    # Opting back into enable_auto_commit: true restores that at-most-once
    # behavior.
    enable_auto_commit: bool = False
    max_poll_records: int = 500
    session_timeout_ms: int = 30000
    max_poll_interval_ms: int = Field(default=300000, ge=1000)
    security_protocol: str = "PLAINTEXT"
    sasl_mechanism: str | None = None
    sasl_username: str | None = None
    sasl_password: str | None = None
    ssl_cafile: str | None = None
    reconnect_delay_seconds: float = 5.0
    max_reconnect_attempts: int = 0   # 0 = infinite


class FtpSourceConfig(BaseModel):
    type: Literal["ftp"]
    host: str
    port: int = 21
    username: str
    password: str
    remote_path: str = "/"
    file_pattern: str = "*"
    move_after_read: str | None = None
    delete_after_read: bool = False
    passive: bool = True
    skip_processed: bool = False


class S3SourceConfig(BaseModel):
    type: Literal["s3"]
    bucket: str
    prefix: str = ""
    file_pattern: str = "*"
    endpoint_url: str | None = None
    region_name: str = "us-east-1"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    move_after_read: str | None = None
    delete_after_read: bool = False
    skip_processed: bool = False
    read_chunk_bytes: int = 0      # 0 = read all at once; >0 = stream in chunks


class SyslogSourceConfig(BaseModel):
    type: Literal["syslog"]
    host: str = "0.0.0.0"
    port: int = 514
    protocol: str = "udp"
    buffer_size: int = 65535
    encoding: str = "utf-8"
    # RFC 6587 framing guards (Wave B): TCP messages over max_message_size are
    # truncated/rejected; max_connections caps concurrent TCP clients.
    max_message_size: int = Field(65535, ge=1024)
    max_connections: int = Field(64, ge=1)


# ── SNMPv3 priv-protocol restriction (v1.5.0/v1.5.1, GH #72) ────────────────
# DES is rejected at config validation on every SNMPv3 config class: it is
# obsoleted (RFC 8996 lineage) and dropped upstream (trishul-snmp #29).
# 3DES-EDE is supported again in v1.5.1 — tsnmp 0.6.2 wire-fixed the #31
# padding-interop defect (harness-validated vs pysnmp peers). The USM
# builders map ``3DES``/``3des``/``3des-ede`` spellings to the wire protocol.

_SNMP_PRIV_PROTOCOL_REMOVED: dict[str, str] = {
    "DES": (
        "DES is obsoleted (RFC 8996 lineage) and dropped by the upstream "
        "trishul-snmp stack"
    ),
}

# Supported SNMPv3 privacy protocols (case-insensitive) — mirrors the USM
# builders on BOTH stacks (``_PRIV_PROTO_NAMES`` legacy + ``_TSNMP_PRIV_PROTOCOLS``
# tsnmp in tram/connectors/snmp/mib_utils.py; a parity test pins the union).
# Any other spelling is rejected at validation instead of silently falling
# back to AES128 at runtime (review C4).
_SNMP_PRIV_PROTOCOL_VALUES: frozenset[str] = frozenset({
    "3DES", "3DES-EDE", "AES", "AES128", "AES192", "AES256",
})


def _reject_removed_priv_protocol(value: str) -> str:
    """Validate SNMPv3 ``priv_protocol`` against the supported set.

    Case-insensitive. DES keeps its v1.5.0 obsoletion message (removed in
    v1.5.0, still removed — use AES128); 3DES-EDE is accepted again in
    v1.5.1 (``3DES``/``3des``/``3des-ede`` spellings); any other spelling is
    rejected with the valid values listed, rather than silently mapping to
    AES128 at runtime."""
    upper = value.upper()
    if upper == "DES":
        raise ValueError(
            f"priv_protocol {value!r} was removed in v1.5.0 — DES is obsoleted "
            "(RFC 8996 lineage) and dropped by the upstream trishul-snmp stack; "
            "use AES128"
        )
    if upper not in _SNMP_PRIV_PROTOCOL_VALUES:
        raise ValueError(
            f"priv_protocol {value!r} is not a supported SNMPv3 privacy protocol "
            "— valid values: AES, AES128, AES192, AES256, 3DES (3DES-EDE; DES "
            "removed — use AES128)"
        )
    return value


class SnmpTrapSourceConfig(BaseModel):
    type: Literal["snmp_trap"]
    host: str = "0.0.0.0"
    port: int = 162
    community: str = "public"
    version: str = "2c"
    mib_dirs: list[str] = Field(default_factory=list)
    mib_modules: list[str] = Field(default_factory=list)
    resolve_oids: bool = True
    # SNMPv3 USM (default stack only; legacy v3 reception fails explicitly)
    security_name: str = ""
    auth_protocol: str = "SHA"
    auth_key: str | None = None
    priv_protocol: str = "AES128"
    priv_key: str | None = None
    context_name: str = ""

    @field_validator("priv_protocol")
    @classmethod
    def validate_priv_protocol(cls, value: str) -> str:
        return _reject_removed_priv_protocol(value)


class SnmpPollSourceConfig(BaseModel):
    type: Literal["snmp_poll"]
    host: str | None = Field(default=None, description="Single agent host; use host or targets")
    targets: list[str] = Field(default_factory=list, max_length=10,
                             description="1–10 distinct device hosts; use targets or host")
    max_concurrency: int = Field(default=4, ge=1, le=10,
                                 description="Maximum concurrent device polls (1–10)")
    target_timeout: float = Field(default=60.0, gt=0,
                                description="Whole-device GET/WALK timeout in seconds")
    timeout: float = Field(default=1.0, gt=0, description="Per-request timeout in seconds")
    retries: int = Field(default=5, ge=0, description="Retries per SNMP request after initial attempt")
    port: int = 161
    community: str = "public"
    version: str = "2c"
    oids: list[str]
    operation: str = "get"
    use_bulk: bool = Field(
        default=True,
        description="Use GETBULK for SNMPv2c/v3 walks (ignored for v1, which uses GETNEXT)",
    )
    max_repetitions: int = Field(
        default=25,
        ge=1,
        le=100,
        description="GETBULK max-repetitions per PDU when use_bulk=True (1–100)",
    )
    mib_dirs: list[str] = Field(default_factory=list)
    mib_modules: list[str] = Field(default_factory=list)
    resolve_oids: bool = True
    yield_rows: bool = False   # True → yield one record per table row (WALK only)
    index_depth: int = 0       # 0=auto, applies to unresolved/numeric keys only
                               # (MIB-resolved keys use structured indices); auto
                               # + unresolved refuses with a SourceError
    classify: bool = False     # True → replace flat fields with _metrics/_labels dicts
    metric_patterns: list[str] = Field(default_factory=list)  # INTEGER globs → metrics (win over label)
    label_patterns: list[str] = Field(default_factory=list)   # INTEGER globs → labels (extend *Id/*ID/*Index/*Port)
    # SNMPv3 USM (used when version="3")
    security_name: str = ""
    auth_protocol: str = "SHA"        # MD5 | SHA | SHA224 | SHA256 | SHA384 | SHA512
    auth_key: str | None = None    # auth passphrase; None → noAuthNoPriv
    priv_protocol: str = "AES128"     # AES | AES128 | AES192 | AES256
    priv_key: str | None = None    # priv passphrase; None → authNoPriv
    context_name: str = ""            # SNMPv3 contextName (usually empty)

    @model_validator(mode="after")
    def check_targets(self) -> SnmpPollSourceConfig:
        if self.host is not None and not self.host.strip():
            raise ValueError("snmp_poll host must be nonempty")
        if bool(self.host) == bool(self.targets):
            raise ValueError("snmp_poll requires exactly one of host or targets")
        if any(not target.strip() for target in self.targets):
            raise ValueError("snmp_poll targets must be nonempty")
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("snmp_poll targets must be distinct")
        return self

    @field_validator("priv_protocol")
    @classmethod
    def validate_priv_protocol(cls, value: str) -> str:
        return _reject_removed_priv_protocol(value)


class MqttSourceConfig(BaseModel):
    type: Literal["mqtt"]
    host: str
    port: int = 1883
    topic: str
    qos: int = Field(default=0, ge=0, le=2)
    client_id: str = ""
    username: str | None = None
    password: str | None = None
    tls: bool = False
    keepalive: int = 60
    reconnect_min_delay: int = Field(default=1, ge=1)
    reconnect_max_delay: int = Field(default=120, ge=1)

    @model_validator(mode="after")
    def validate_reconnect_delays(self) -> MqttSourceConfig:
        if self.reconnect_min_delay > self.reconnect_max_delay:
            raise ValueError("reconnect_min_delay must be <= reconnect_max_delay")
        return self


class AmqpSourceConfig(BaseModel):
    type: Literal["amqp"]
    url: str = "amqp://guest:guest@localhost:5672/"
    queue: str
    prefetch_count: int = Field(default=10, ge=1)
    auto_ack: bool = False
    # V18-01 §7 replay identity: source_unit_id() is
    # ``{queue}/{producer message ID}`` and the connector returns None
    # identity when no producer message ID is present. require_message_id:
    # true asks the connector to verify presence; delivery.contract: strict
    # rejects AMQP sources without it (no durable replay identity).
    require_message_id: bool = False
    declare_queue: bool = False
    durable: bool = True
    exchange: str | None = None
    exchange_type: str = "topic"
    routing_key: str | None = None


class NatsSourceConfig(BaseModel):
    type: Literal["nats"]
    servers: list[str] = Field(default_factory=lambda: ["nats://localhost:4222"])
    subject: str
    queue_group: str | None = None   # None → use pipeline name at runtime; "" → broadcast
    credentials_file: str | None = None
    max_reconnect_attempts: int = -1   # -1 = infinite
    reconnect_time_wait: float = 2.0


class GnmiSourceConfig(BaseModel):
    type: Literal["gnmi"]
    host: str
    port: int = 57400
    username: str = ""
    password: str = ""
    tls: bool = True
    tls_ca: str | None = None
    tls_client_cert: str | None = None
    tls_client_key: str | None = None
    subscriptions: list[dict[str, Any]] = Field(default_factory=list)
    subscription_mode: Literal["once", "poll", "stream"] = "stream"
    poll_interval_seconds: int = 60
    reconnect_delay_seconds: float = 5.0
    max_reconnect_attempts: int = 0

    @model_validator(mode="after")
    def validate_mtls_pair(self) -> GnmiSourceConfig:
        if bool(self.tls_client_cert) != bool(self.tls_client_key):
            raise ValueError(
                "tls_client_cert and tls_client_key must both be provided together"
            )
        if not self.tls and (self.tls_client_cert or self.tls_client_key):
            raise ValueError(
                "tls_client_cert and tls_client_key require tls=True"
            )
        return self


class SqlSourceConfig(BaseModel):
    type: Literal["sql"]
    connection_url: str
    query: str
    params: dict[str, Any] = Field(default_factory=dict)
    chunk_size: int = 0


class InfluxDbSourceConfig(BaseModel):
    type: Literal["influxdb"]
    url: str
    token: str
    org: str
    query: str
    timeout: int = 30


class RedisSourceConfig(BaseModel):
    type: Literal["redis"]
    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str | None = None
    mode: Literal["list", "stream"] = "list"
    key: str
    count: int = 100
    block_ms: int = 1000
    start_id: str = "$"
    delete_after_read: bool = False


class GcsSourceConfig(BaseModel):
    type: Literal["gcs"]
    bucket: str
    prefix: str = ""
    file_pattern: str = "*"
    service_account_json: str | None = None
    move_after_read: str | None = None
    delete_after_read: bool = False
    skip_processed: bool = False


class AzureBlobSourceConfig(BaseModel):
    type: Literal["azure_blob"]
    connection_string: str | None = None
    account_name: str | None = None
    account_key: str | None = None
    container: str
    prefix: str = ""
    file_pattern: str = "*"
    move_after_read: str | None = None
    delete_after_read: bool = False
    skip_processed: bool = False
    copy_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        description="Maximum seconds to wait for server-side blob copy during move_after_read.",
    )


# v0.5.0 new sources


class WebhookSourceConfig(BaseModel):
    type: Literal["webhook"]
    path: str
    secret: str | None = None
    # ge=1: queue.Queue treats maxsize<=0 as "infinite", silently reopening the
    # unbounded-memory DoS (F1).
    max_queue_size: int = Field(default=1000, ge=1)


class WebSocketSourceConfig(BaseModel):
    type: Literal["websocket"]
    url: str
    extra_headers: dict[str, str] = Field(default_factory=dict)
    ping_interval: int = 20
    reconnect: bool = True
    reconnect_delay: int = 5


class ElasticsearchSourceConfig(BaseModel):
    type: Literal["elasticsearch"]
    hosts: list[str]
    index: str
    query: dict[str, Any] = Field(default_factory=lambda: {"match_all": {}})
    scroll: str = "2m"
    batch_size: int = 500
    username: str | None = None
    password: str | None = None
    api_key: str | None = None
    ca_certs: str | None = None
    verify_certs: bool = True


class PrometheusRWSourceConfig(BaseModel):
    type: Literal["prometheus_rw"]
    path: str = "prom-rw"
    secret: str | None = None
    max_decompressed_bytes: int | None = Field(
        default=None,
        ge=1,
        description="Maximum allowed decompressed Snappy payload size in bytes.",
    )


class ClickHouseSourceConfig(BaseModel):
    type: Literal["clickhouse"]
    host: str = "localhost"
    port: int = 9000
    database: str = "default"
    username: str = "default"
    password: str = ""
    query: str
    params: dict[str, Any] = Field(default_factory=dict)
    chunk_size: int = 0
    secure: bool = False
    verify: bool = True
    connect_timeout: int = 10
    send_receive_timeout: int = 300


class CorbaSourceConfig(BaseModel):
    """CORBA source — calls a remote CORBA operation via DII (no compiled stubs needed).

    Requires omniORBpy: ``pip install tram[corba]``

    Config keys:
        ior              (str, optional)  Direct IOR string (mutually exclusive with naming_service)
        naming_service   (str, optional)  corbaloc URI e.g. "corbaloc:iiop:host:2809/NameService"
        object_name      (str, optional)  Path in NamingService e.g. "PM/PMCollect" (used with naming_service)
        operation        (str, required)  CORBA operation name to invoke
        args             (list, default [])  Positional arguments (simple Python scalars)
        timeout_seconds  (int, default 30)  ORB request timeout
        skip_processed   (bool, default False)  Skip invocations already recorded in DB
        dedupe_window_seconds (int, default 300)  Time-bucket width for the skip_processed
                                             key, so the same operation+args is deduped
                                             within a window but the next scheduled run
                                             (fresh bucket) runs again
    """
    type: Literal["corba"]
    ior: str | None = None
    naming_service: str | None = None
    object_name: str | None = None
    operation: str
    args: list = Field(default_factory=list)
    timeout_seconds: int = 30
    skip_processed: bool = False
    dedupe_window_seconds: int = Field(300, ge=1)

    @model_validator(mode="after")
    def check_endpoint(self) -> CorbaSourceConfig:
        if not self.ior and not self.naming_service:
            raise ValueError("Either 'ior' or 'naming_service' must be provided")
        return self


SourceConfig = Annotated[
    SFTPSourceConfig | LocalSourceConfig | RestSourceConfig | KafkaSourceConfig | FtpSourceConfig | S3SourceConfig | SyslogSourceConfig | SnmpTrapSourceConfig | SnmpPollSourceConfig | MqttSourceConfig | AmqpSourceConfig | NatsSourceConfig | GnmiSourceConfig | SqlSourceConfig | ClickHouseSourceConfig | InfluxDbSourceConfig | RedisSourceConfig | GcsSourceConfig | AzureBlobSourceConfig | WebhookSourceConfig | WebSocketSourceConfig | ElasticsearchSourceConfig | PrometheusRWSourceConfig | CorbaSourceConfig,
    Field(discriminator="type"),
]


# ── Transforms ─────────────────────────────────────────────────────────────
# (defined before Sinks so sink classes can reference TransformConfig)


class RenameTransformConfig(BaseModel):
    type: Literal["rename"]
    fields: dict[str, str]


class CastTransformConfig(BaseModel):
    type: Literal["cast"]
    fields: dict[str, Literal["str", "int", "float", "bool", "datetime"]]


class AddFieldTransformConfig(BaseModel):
    type: Literal["add_field"]
    fields: dict[str, str]


class DropTransformConfig(BaseModel):
    type: Literal["drop"]
    fields: list[str] | dict[str, list[Any]]

    @field_validator("fields")
    @classmethod
    def validate_fields(cls, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(item, list):
                    raise ValueError(
                        f"conditional drop field '{key}' must map to a list of values"
                    )
        return value


class ValueMapTransformConfig(BaseModel):
    type: Literal["value_map"]
    field: str
    mapping: dict[str, Any]
    default: Any | None = None


class FilterTransformConfig(BaseModel):
    type: Literal["filter"]
    condition: str


class FlattenTransformConfig(BaseModel):
    type: Literal["flatten"]
    separator: str = "_"
    max_depth: int = 0
    prefix: str = ""


class TimestampNormalizeTransformConfig(BaseModel):
    type: Literal["timestamp_normalize"]
    fields: list[str]
    input_format: str | None = None
    output_format: str = "iso"
    on_error: Literal["raise", "null", "keep"] = "raise"
    source_timezone: str | None = None

    @field_validator("source_timezone")
    @classmethod
    def validate_source_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(
                    f"source_timezone must be a valid IANA timezone name, got {value!r}"
                ) from exc
        return value


class AggregateTransformConfig(BaseModel):
    type: Literal["aggregate"]
    group_by: list[str] = Field(default_factory=list)
    operations: dict[str, Any]


# Stateful transform types (design F.1 §6). The registry drives the §6
# mode-gating validators, the controller's _start_stream broadcast guard, and
# the linter's stateful+broadcast warning.
_STATEFUL_TRANSFORM_TYPES = ("counter_delta", "window_aggregate")

# Transforms that read per-chunk runtime metadata written onto the SHARED
# instance via set_runtime_meta() right before apply() (executor
# _set_transform_runtime_meta). With thread_workers > 1 the write/read pair
# races across chunk threads — a record can carry another file's metadata —
# so they are gated to thread_workers == 1 exactly like stateful transforms.
_META_AWARE_TRANSFORM_TYPES = ("inject_meta",)


class CounterDeltaTransformConfig(BaseModel):
    """Per-key counter deltas with Counter32/64 wrap correction and rates (F.1 §4/§7).

    ``fields`` are dotted paths to cumulative counter values; per configured
    field ``f`` the transform emits ``f_delta`` and/or ``f_rate`` alongside the
    original (``keep_raw: false`` drops the raw value). Counter identity is
    (source identity from the chunk's ``source_host`` meta, ``key_fields``
    values, field path). Requires the ``TRAM_STATEFUL_TRANSFORMS`` flag (on by
    default) and is rejected in sink-level transforms or with
    ``thread_workers > 1`` (§6).
    """

    type: Literal["counter_delta"]
    fields: list[str]
    key_fields: list[str] = Field(default_factory=lambda: ["_index"])
    timestamp_field: str | list[str] = ["_polled_at", "timestamp"]
    width: Literal["auto", 32, 64] = "auto"
    output: Literal["delta", "rate", "both"] = "both"
    keep_raw: bool = True
    first_sample: Literal["pass", "drop"] = "pass"
    reset_threshold: float = 0.5
    max_gap_seconds: float | None = None
    on_error: Literal["raise", "null", "keep"] = "raise"
    max_keys: int = Field(50_000, ge=1)
    state_ttl_seconds: float | None = Field(default=None, gt=0)

    @field_validator("fields")
    @classmethod
    def validate_fields(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("fields must not be empty")
        return value

    @field_validator("reset_threshold")
    @classmethod
    def validate_reset_threshold(cls, value: float) -> float:
        if not 0 < value < 1:
            raise ValueError("reset_threshold must be between 0 and 1 (exclusive)")
        return value

    @field_validator("max_gap_seconds")
    @classmethod
    def validate_max_gap(cls, value: float | None) -> float | None:
        if value is not None and value <= 0:
            raise ValueError("max_gap_seconds must be > 0")
        return value


class WindowAggregateTransformConfig(BaseModel):
    """Tumbling epoch-aligned UTC window aggregation (design F.1 §5/§7).

    Accumulates op-relevant running values (not raw samples) per group+window
    in the pipeline's durable state blob; a window finalizes (emits with
    ``window_complete: true``) when the watermark — max event time observed
    minus ``allowed_lateness_seconds`` — passes its end. Records for an
    already-finalized window are dropped and counted in
    ``TRANSFORM_WINDOW_LATE_DROPPED_TOTAL``. ``close(flush=True)`` (a manual
    flush run, or a graceful stream stop honoring ``flush_on_close``) emits
    open windows with ``window_complete: false`` and clears them from the
    saved state; a crashed stream keeps its open windows in state so a
    redispatch continues them. Stateful: same mode gating as
    ``counter_delta`` (§6).
    """

    type: Literal["window_aggregate"]
    window_seconds: int = Field(900, ge=1)
    allowed_lateness_seconds: int = Field(60, ge=0)
    timestamp_field: str | list[str] = ["_polled_at", "timestamp"]
    group_by: list[str] = Field(default_factory=list)
    operations: dict[str, Any]
    group_key_format: Literal["legacy_v1", "structured_v2"] = "legacy_v1"
    flush_on_close: bool = False
    max_future_skew_seconds: float | None = Field(default=300.0, ge=0)
    align_timezone: str = "UTC"
    max_groups: int = Field(default=100_000, ge=1)

    @field_validator("align_timezone")
    @classmethod
    def validate_align_timezone(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid align_timezone {v!r}: {exc}") from exc
        return v

    @field_validator("operations")
    @classmethod
    def validate_operations(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("operations must not be empty")
        return value


class EnrichTransformConfig(BaseModel):
    type: Literal["enrich"]
    lookup_file: str
    lookup_format: Literal["csv", "json"] = "csv"
    join_key: str
    lookup_key: str | None = None
    add_fields: list[str] | None = None
    prefix: str = ""
    on_miss: Literal["keep", "null_fields"] = "keep"


class ExplodeTransformConfig(BaseModel):
    type: Literal["explode"]
    field: str
    include_index: bool = False
    index_field: str = "index"
    drop_source: bool = True


class DeduplicateTransformConfig(BaseModel):
    type: Literal["deduplicate"]
    fields: list[str]
    keep: Literal["first", "last"] = "first"


class RegexExtractTransformConfig(BaseModel):
    type: Literal["regex_extract"]
    field: str
    pattern: str
    destination: str | None = None
    on_no_match: Literal["keep", "null", "drop"] = "keep"


class InjectMetaTransformConfig(BaseModel):
    type: Literal["inject_meta"]
    fields: dict[str, str] = Field(default_factory=dict)
    include_all: bool = False
    prefix: str = ""
    on_missing: Literal["skip", "null"] = "skip"


class TemplateTransformConfig(BaseModel):
    type: Literal["template"]
    fields: dict[str, str]


class MaskTransformConfig(BaseModel):
    type: Literal["mask"]
    fields: list[str]
    mode: Literal["redact", "hash", "partial"] = "redact"
    placeholder: str = "***"
    visible_start: int = 2
    visible_end: int = 2


class ValidateTransformConfig(BaseModel):
    type: Literal["validate"]
    rules: dict[str, Any]
    on_invalid: Literal["drop", "raise"] = "drop"


class SortTransformConfig(BaseModel):
    type: Literal["sort"]
    fields: list[str]
    reverse: bool = False


class LimitTransformConfig(BaseModel):
    type: Literal["limit"]
    count: int


class JmesPathExtractTransformConfig(BaseModel):
    type: Literal["jmespath"]
    fields: dict[str, str]


class UnnestTransformConfig(BaseModel):
    type: Literal["unnest"]
    field: str
    prefix: str = ""
    drop_source: bool = True
    on_non_dict: Literal["keep", "drop", "raise"] = "keep"


class MeltTransformConfig(BaseModel):
    type: Literal["melt"]
    value_field: str
    label_fields: list[str] = Field(default_factory=list)
    metric_name_col: str = "metric_name"
    metric_value_col: str = "metric_value"
    drop_source: bool = True
    include_only: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


class CoalesceFieldRuleConfig(BaseModel):
    sources: list[str]
    default: Any | None = None
    empty_values: list[Any] = Field(default_factory=lambda: [None, ""])

    @field_validator("sources")
    @classmethod
    def validate_sources(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("sources must not be empty")
        return value


class CoalesceFieldsTransformConfig(BaseModel):
    type: Literal["coalesce_fields"]
    fields: dict[str, CoalesceFieldRuleConfig]


class SelectFromListSelectionConfig(BaseModel):
    name: str | None = None
    match: dict[str, Any] | None = None
    first_item: bool = False
    output: dict[str, str]

    @field_validator("output")
    @classmethod
    def validate_output(cls, value: dict[str, str]) -> dict[str, str]:
        if not value:
            raise ValueError("output must not be empty")
        return value

    @model_validator(mode="after")
    def validate_selector_mode(self):
        has_match = self.match is not None
        has_first = self.first_item
        if has_match == has_first:
            raise ValueError("exactly one of match or first_item=true must be set")
        return self


class SelectFromListTransformConfig(BaseModel):
    type: Literal["select_from_list"]
    field: str
    select: list[SelectFromListSelectionConfig]
    on_no_match: Literal["null_fields", "raise"] = "null_fields"

    @field_validator("select")
    @classmethod
    def validate_select_non_empty(cls, value: list[SelectFromListSelectionConfig]):
        if not value:
            raise ValueError("select must not be empty")
        return value

    @model_validator(mode="after")
    def validate_duplicate_outputs(self):
        seen: set[str] = set()
        for selection in self.select:
            for output_field in selection.output.values():
                if output_field in seen:
                    raise ValueError(f"duplicate output field '{output_field}' across selections")
                seen.add(output_field)
        return self


class ProjectFieldConfig(BaseModel):
    source: str | None = None
    source_any: list[str] = Field(default_factory=list)
    default: Any | None = None
    required: bool = False

    @model_validator(mode="after")
    def validate_source_mode(self):
        has_source = self.source is not None
        has_source_any = bool(self.source_any)
        if has_source == has_source_any:
            raise ValueError("exactly one of source or source_any must be set")
        return self


class ProjectTransformConfig(BaseModel):
    type: Literal["project"]
    fields: dict[str, str | ProjectFieldConfig]

    @field_validator("fields")
    @classmethod
    def validate_fields(cls, value: dict[str, str | ProjectFieldConfig]):
        if not value:
            raise ValueError("fields must not be empty")
        return value


class JsonFlattenTransformConfig(BaseModel):
    type: Literal["json_flatten"]
    explode_paths: list[str] = Field(default_factory=list)
    separator: str = "."
    keep_empty_rows: bool = True
    preserve_lists: bool = True
    max_depth: int = 0
    zip_groups: list[JsonFlattenZipGroupConfig] = Field(default_factory=list)
    choice_unwrap: JsonFlattenChoiceUnwrapConfig | None = None
    drop_paths: list[str] = Field(default_factory=list)


class JsonFlattenZipGroupConfig(BaseModel):
    fields: dict[str, str]
    strict: bool = True


class JsonFlattenChoiceUnwrapConfig(BaseModel):
    paths: list[str]
    mode: Literal["keep", "value", "both"] = "value"
    type_suffix: str = "_type"
    value_suffix: str = ""


class HexDecodeOverrideConfig(BaseModel):
    path: str
    decode_as: str
    format: str | None = None
    bit_length_field: str | None = None
    mapping: dict[int, str] = Field(default_factory=dict)
    output: Literal["names", "indexes", "both"] | None = None


class HexDecodeTransformConfig(BaseModel):
    type: Literal["hex_decode"]
    mode: Literal["hex", "utf8_or_hex", "latin1_or_hex"] = "utf8_or_hex"
    preserve_original: bool = False
    original_suffix: str = "_hex"
    overrides: list[HexDecodeOverrideConfig] = Field(default_factory=list)


TransformConfig = Annotated[
    RenameTransformConfig | CastTransformConfig | AddFieldTransformConfig | DropTransformConfig | ValueMapTransformConfig | FilterTransformConfig | FlattenTransformConfig | TimestampNormalizeTransformConfig | AggregateTransformConfig | CounterDeltaTransformConfig | WindowAggregateTransformConfig | EnrichTransformConfig | ExplodeTransformConfig | DeduplicateTransformConfig | RegexExtractTransformConfig | InjectMetaTransformConfig | TemplateTransformConfig | MaskTransformConfig | ValidateTransformConfig | SortTransformConfig | LimitTransformConfig | JmesPathExtractTransformConfig | UnnestTransformConfig | MeltTransformConfig | CoalesceFieldsTransformConfig | SelectFromListTransformConfig | ProjectTransformConfig | JsonFlattenTransformConfig | HexDecodeTransformConfig,
    Field(discriminator="type"),
]


# ── Sinks ──────────────────────────────────────────────────────────────────


class FileSinkConfigMixin(BaseModel):
    file_mode: Literal["append", "single"] = "append"
    max_records: int | None = None
    max_time: int | None = None
    max_bytes: int | None = None
    max_index: int = 99999

    @model_validator(mode="after")
    def validate_file_sink_rollover(self):
        for field_name in ("max_records", "max_time", "max_bytes"):
            value = getattr(self, field_name)
            if value is not None and value < 1:
                raise ValueError(f"{field_name} must be >= 1")
        if self.max_index < 1:
            raise ValueError("max_index must be >= 1")
        if self.file_mode == "single" and any(
            value is not None for value in (self.max_records, self.max_time, self.max_bytes)
        ):
            raise ValueError("max_records/max_time/max_bytes require file_mode=append")
        return self


class SinkCommonFieldsMixin(BaseModel):
    """Fields every sink config carries (review E1).

    Previously copy-pasted verbatim into all 20 sink classes; the mixin
    guarantees the fields never drift. Field names/types/defaults are exactly
    what the per-class blocks declared — the discriminated SinkConfig union and
    the /api/config/schema + /api/plugins field metadata depend on them.
    """

    condition: str | None = None
    transforms: list[TransformConfig] = Field(default_factory=list)
    retry_count: int = 0
    retry_delay_seconds: float = 1.0
    circuit_breaker_threshold: int = 0
    # How long the breaker stays open after tripping (review D3); the 60s
    # default matches the pre-configurable behavior.
    circuit_breaker_window_seconds: float = Field(default=60.0, gt=0)
    serializer_out: SerializerConfig | None = None  # per-sink override; None = use global


class SFTPSinkConfig(FileSinkConfigMixin, SinkCommonFieldsMixin):
    type: Literal["sftp"]
    host: str
    port: int = 22
    username: str
    password: str | None = None
    private_key_path: str | None = None
    remote_path: str
    filename_template: str = "{pipeline}_{timestamp}.bin"

    @model_validator(mode="after")
    def check_auth(self) -> SFTPSinkConfig:
        if self.password is None and self.private_key_path is None:
            raise ValueError("Either password or private_key_path must be provided")
        return self


class LocalSinkConfig(FileSinkConfigMixin, SinkCommonFieldsMixin):
    type: Literal["local"]
    path: str
    filename_template: str = "{pipeline}_{timestamp}.bin"
    overwrite: bool = True


class RestSinkConfig(SinkCommonFieldsMixin):
    type: Literal["rest"]
    url: str
    method: str = "POST"
    headers: dict[str, str] = Field(default_factory=dict)
    content_type: str = "application/json"
    auth_type: Literal["none", "basic", "bearer", "apikey"] = "none"
    username: str | None = None
    password: str | None = None
    token: str | None = None
    api_key: str | None = None
    api_key_header: str = "X-API-Key"
    timeout: int = 30
    verify_ssl: bool = True
    expected_status: list[int] = Field(default_factory=lambda: [200, 201, 202, 204])



class KafkaSinkConfig(SinkCommonFieldsMixin):
    type: Literal["kafka"]
    brokers: list[str]
    topic: str
    key_field: str | None = None
    security_protocol: str = "PLAINTEXT"
    sasl_mechanism: str | None = None
    sasl_username: str | None = None
    sasl_password: str | None = None
    ssl_cafile: str | None = None
    acks: str | int = "all"
    compression_type: str | None = None
    # Bounded-batch sends (issue #76): a source batch is delivered as multiple
    # messages when it exceeds either cap. Both caps must stay <= the client
    # max_request_size so no message is ever rejected as too large; a failed
    # chunk surfaces as a run error (at-least-once across chunks, duplicates
    # possible on retry).
    chunk_records: int = Field(default=1000, ge=1)
    chunk_bytes: int = Field(default=524288, ge=1)
    max_request_size: int = Field(default=1048576, ge=1)
    producer_max_retries: int = Field(default=3, ge=0)
    producer_retry_backoff_seconds: float = Field(default=0.25, ge=0.0)
    producer_max_backoff_seconds: float = Field(default=5.0, ge=0.0)

    @model_validator(mode="after")
    def validate_chunk_caps(self) -> KafkaSinkConfig:
        if self.chunk_bytes > self.max_request_size:
            raise ValueError(
                f"chunk_bytes ({self.chunk_bytes}) must be <= max_request_size "
                f"({self.max_request_size})"
            )
        return self



class OpenSearchSinkConfig(SinkCommonFieldsMixin):
    type: Literal["opensearch"]
    hosts: list[str]
    index: str
    id_field: str | None = None
    pipeline: str | None = None
    username: str | None = None
    password: str | None = None
    verify_ssl: bool = True
    use_ssl: bool = False
    timeout: int = 30
    chunk_size: int = 500
    refresh: str = "false"
    max_429_retries: int | None = Field(default=None, ge=0)
    max_backoff_seconds: float = Field(default=60.0, ge=0)



class FtpSinkConfig(SinkCommonFieldsMixin):
    type: Literal["ftp"]
    host: str
    port: int = 21
    username: str
    password: str
    remote_path: str = "/"
    filename_template: str = "{pipeline}_{timestamp}.bin"
    passive: bool = True



class VesSinkConfig(SinkCommonFieldsMixin):
    type: Literal["ves"]
    url: str
    domain: str = "other"
    source_name: str = "tram"
    reporting_entity_name: str = "tram"
    priority: str = "Normal"
    version: str = "4.1"
    auth_type: str = "none"
    username: str = ""
    password: str = ""
    token: str = ""
    expected_status: list[int] = Field(default_factory=lambda: [202])



class S3SinkConfig(SinkCommonFieldsMixin):
    type: Literal["s3"]
    bucket: str
    key_template: str = "{pipeline}_{timestamp}.bin"
    endpoint_url: str | None = None
    region_name: str = "us-east-1"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    content_type: str = "application/json"
    multipart_threshold_bytes: int = Field(default=100 * 1024 * 1024, ge=1)
    multipart_chunksize_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    multipart_max_concurrency: int = Field(default=4, ge=1)
    connect_timeout: float = Field(
        default=10.0,
        gt=0,
        description="S3 HTTP connection timeout in seconds.",
    )
    read_timeout: float = Field(
        default=60.0,
        gt=0,
        description="S3 HTTP read timeout in seconds.",
    )



class VarbindConfig(BaseModel):
    """Explicit varbind specification for SNMP trap sink."""

    oid: str
    value_field: str
    type: Literal["Integer32", "OctetString", "Counter32", "Gauge32", "TimeTicks"] = "OctetString"


class SnmpTrapSinkConfig(SinkCommonFieldsMixin):
    type: Literal["snmp_trap"]
    host: str
    port: int = 162
    community: str = "public"
    version: str = "2c"
    trap_oid: str = Field(
        default="1.3.6.1.4.1.0",
        validation_alias=AliasChoices("trap_oid", "enterprise_oid"),
    )
    mib_dirs: list[str] = Field(default_factory=list)
    mib_modules: list[str] = Field(default_factory=list)
    varbinds: list[VarbindConfig] = Field(default_factory=list)
    # SNMPv3 USM (used when version="3")
    security_name: str = ""
    auth_protocol: str = "SHA"
    auth_key: str | None = None
    priv_protocol: str = "AES128"
    priv_key: str | None = None
    context_name: str = ""

    @field_validator("priv_protocol")
    @classmethod
    def validate_priv_protocol(cls, value: str) -> str:
        return _reject_removed_priv_protocol(value)



class MqttSinkConfig(SinkCommonFieldsMixin):
    type: Literal["mqtt"]
    host: str
    port: int = 1883
    topic: str
    qos: int = Field(default=0, ge=0, le=2)
    retain: bool = False
    username: str | None = None
    password: str | None = None
    tls: bool = False
    client_id: str = ""
    keepalive: int = 60
    publish_timeout_seconds: float = Field(default=30.0, gt=0)



class AmqpSinkConfig(SinkCommonFieldsMixin):
    type: Literal["amqp"]
    url: str = "amqp://guest:guest@localhost:5672/"
    exchange: str = ""
    routing_key: str = ""
    content_type: str = "application/json"
    declare_exchange: bool = False
    exchange_type: str = "topic"
    durable: bool = True



class NatsSinkConfig(SinkCommonFieldsMixin):
    type: Literal["nats"]
    servers: list[str] = Field(default_factory=lambda: ["nats://localhost:4222"])
    subject: str
    credentials_file: str | None = None



class SqlSinkConfig(SinkCommonFieldsMixin):
    type: Literal["sql"]
    connection_url: str
    table: str
    mode: Literal["insert", "upsert"] = "insert"
    upsert_keys: list[str] = Field(default_factory=list)
    chunk_size: int = Field(
        default=500,
        ge=1,
        description="Number of rows inserted per SQL batch.",
    )



class InfluxDbSinkConfig(SinkCommonFieldsMixin):
    type: Literal["influxdb"]
    url: str
    token: str
    org: str
    bucket: str
    measurement: str
    tag_fields: list[str] = Field(default_factory=list)
    timestamp_field: str | None = None
    precision: Literal["ns", "us", "ms", "s"] = "ns"
    timeout_ms: int = Field(
        default=30_000,
        ge=1,
        description="HTTP client timeout in milliseconds for InfluxDB writes.",
    )



class RedisSinkConfig(SinkCommonFieldsMixin):
    type: Literal["redis"]
    host: str = "localhost"
    port: int = 6379
    db: int = 0
    password: str | None = None
    mode: Literal["list", "pubsub", "stream"] = "list"
    key: str
    max_len: int | None = None



class GcsSinkConfig(SinkCommonFieldsMixin):
    type: Literal["gcs"]
    bucket: str
    blob_template: str = "{pipeline}_{timestamp}.bin"
    service_account_json: str | None = None
    content_type: str = "application/json"



class AzureBlobSinkConfig(SinkCommonFieldsMixin):
    type: Literal["azure_blob"]
    connection_string: str | None = None
    account_name: str | None = None
    account_key: str | None = None
    container: str
    blob_template: str = "{pipeline}_{timestamp}.bin"
    content_type: str = "application/json"
    overwrite: bool = True



# v0.5.0 new sinks


class WebSocketSinkConfig(SinkCommonFieldsMixin):
    type: Literal["websocket"]
    url: str
    extra_headers: dict[str, str] = Field(default_factory=dict)



class ElasticsearchSinkConfig(SinkCommonFieldsMixin):
    type: Literal["elasticsearch"]
    hosts: list[str]
    index_template: str
    id_field: str | None = None
    chunk_size: int = 500
    refresh: str = "false"
    username: str | None = None
    password: str | None = None
    api_key: str | None = None
    ca_certs: str | None = None
    pipeline: str | None = None



class ClickHouseSinkConfig(SinkCommonFieldsMixin):
    type: Literal["clickhouse"]
    host: str = "localhost"
    port: int = 9000
    database: str = "default"
    username: str = "default"
    password: str = ""
    table: str
    secure: bool = False
    verify: bool = True
    connect_timeout: int = 10
    send_receive_timeout: int = 300

    # Batching — accumulate rows before flushing to prevent ClickHouse "too many parts"
    batch_size: int = 5000
    batch_timeout_seconds: float = 2.0
    batch_flush_on_stop: bool = True
    max_buffer_rows: int = Field(
        default=100_000,
        ge=0,
        description="Maximum buffered rows before rejecting writes (0 disables the cap).",
    )


SinkConfig = Annotated[
    SFTPSinkConfig | LocalSinkConfig | RestSinkConfig | KafkaSinkConfig | OpenSearchSinkConfig | FtpSinkConfig | VesSinkConfig | S3SinkConfig | SnmpTrapSinkConfig | MqttSinkConfig | AmqpSinkConfig | NatsSinkConfig | SqlSinkConfig | ClickHouseSinkConfig | InfluxDbSinkConfig | RedisSinkConfig | GcsSinkConfig | AzureBlobSinkConfig | WebSocketSinkConfig | ElasticsearchSinkConfig,
    Field(discriminator="type"),
]


# ── Serializers ────────────────────────────────────────────────────────────


class JsonSerializerConfig(BaseModel):
    type: Literal["json"]
    indent: int | None = None
    ensure_ascii: bool = True


class CsvSerializerConfig(BaseModel):
    type: Literal["csv"]
    delimiter: str = ","
    has_header: bool = True
    quotechar: str = '"'


class XmlSerializerConfig(BaseModel):
    type: Literal["xml"]
    root_element: str = "records"
    record_element: str = "record"
    encoding: str = "utf-8"


class AvroSerializerConfig(BaseModel):
    model_config = {"populate_by_name": True}
    type: Literal["avro"]
    avro_schema: str | None = Field(default=None, alias="schema")
    schema_file: str | None = None
    schema_registry_url: str | None = None
    schema_registry_username: str | None = Field(
        default=None,
        description="Optional HTTP Basic Auth username for the Schema Registry.",
    )
    schema_registry_password: str | None = Field(
        default=None,
        description="Optional HTTP Basic Auth password for the Schema Registry.",
    )
    schema_registry_subject: str | None = None
    schema_registry_id: int | None = None
    use_magic_bytes: bool = True

    @model_validator(mode="after")
    def check_schema(self) -> AvroSerializerConfig:
        has_inline = bool(self.avro_schema or self.schema_file)
        has_registry = bool(self.schema_registry_url or os.environ.get("TRAM_SCHEMA_REGISTRY_URL"))
        if not has_inline and not has_registry:
            raise ValueError(
                "Avro serializer requires either 'schema'/'schema_file' or 'schema_registry_url'"
            )
        return self


class ProtobufSerializerConfig(BaseModel):
    type: Literal["protobuf"]
    schema_file: str
    message_class: str
    framing: Literal["length_delimited", "none"] = "length_delimited"
    schema_registry_url: str | None = None
    schema_registry_username: str | None = Field(
        default=None,
        description="Optional HTTP Basic Auth username for the Schema Registry.",
    )
    schema_registry_password: str | None = Field(
        default=None,
        description="Optional HTTP Basic Auth password for the Schema Registry.",
    )
    schema_registry_subject: str | None = None
    schema_registry_id: int | None = None
    use_magic_bytes: bool = True
    # Keep original proto field names (snake_case) in decoded records instead of
    # converting to lowerCamelCase (GH #83). The key convention is wire-visible
    # to downstream consumers, so the default preserves today's camelCase output.
    preserve_keys: bool = False


class ParquetSerializerConfig(BaseModel):
    type: Literal["parquet"]
    compression: Literal["snappy", "gzip", "brotli", "none"] = "snappy"


class MsgpackSerializerConfig(BaseModel):
    type: Literal["msgpack"]


class NdjsonSerializerConfig(BaseModel):
    type: Literal["ndjson"]
    ensure_ascii: bool = False
    strict: bool = False
    newline: str = "\n"


class BytesSerializerConfig(BaseModel):
    type: Literal["bytes"]
    encoding: Literal["base64", "hex", "none"] = "base64"


class TextSerializerConfig(BaseModel):
    type: Literal["text"]
    encoding: str = "utf-8"
    skip_empty: bool = True
    line_field: str = "_line"
    include_line_num: bool = True
    newline: str = "\n"


class Asn1SerializerConfig(BaseModel):
    type: Literal["asn1"]
    schema_file: str
    message_class: str | None = None
    message_classes: list[str] | None = None
    encoding: Literal["ber", "der", "per", "uper", "xer", "jer"] = "ber"
    split_records: bool = False
    # Dot-notation path to the record list inside a decoded single-frame
    # document (GH #19). record_chunk_size then chunks the fan-out lazily.
    split_path: str | None = None
    # Dict of sibling values copied (deep) into every emitted split record.
    split_path_context: dict[str, Any] | None = None

    @model_validator(mode="after")
    def check_message_fields(self) -> Asn1SerializerConfig:
        if bool(self.message_class) == bool(self.message_classes):
            raise ValueError(
                "Exactly one of 'message_class' or 'message_classes' must be provided"
            )
        if self.split_records and self.encoding != "ber":
            raise ValueError("split_records is only supported when encoding='ber'")
        if self.split_records and self.split_path:
            raise ValueError(
                "split_records and split_path are mutually exclusive — split_path "
                "splits records inside a single decoded document, split_records "
                "splits at the BER frame boundary"
            )
        if self.split_path is None and self.split_path_context is not None:
            raise ValueError("split_path_context requires split_path to be configured")
        return self


class PmXmlSerializerConfig(BaseModel):
    type: Literal["pm_xml"]
    encoding: str = "utf-8"
    add_managed_element: bool = True
    add_duration: bool = False
    numeric_values: bool = True


class PmJsonSerializerConfig(BaseModel):
    type: Literal["pm_json"]
    encoding: str = "utf-8"
    add_managed_element: bool = True
    add_duration: bool = False
    numeric_values: bool = True
    indent: int | None = None


SerializerConfig = Annotated[
    JsonSerializerConfig | CsvSerializerConfig | XmlSerializerConfig | AvroSerializerConfig | ProtobufSerializerConfig | ParquetSerializerConfig | MsgpackSerializerConfig | NdjsonSerializerConfig | BytesSerializerConfig | TextSerializerConfig | Asn1SerializerConfig | PmXmlSerializerConfig | PmJsonSerializerConfig,
    Field(discriminator="type"),
]


# Rebuild all sink config models now that SerializerConfig is fully defined.
# Sink configs reference SerializerConfig (for per-sink serializer_out) but are
# defined before it in the file. Pydantic v2 requires model_rebuild() after all
# forward-referenced types are available.
_SINK_CONFIG_CLASSES = [
    SinkCommonFieldsMixin, SFTPSinkConfig, LocalSinkConfig, RestSinkConfig,
    KafkaSinkConfig, OpenSearchSinkConfig, FtpSinkConfig, VesSinkConfig,
    S3SinkConfig, SnmpTrapSinkConfig, MqttSinkConfig, AmqpSinkConfig,
    NatsSinkConfig, SqlSinkConfig, ClickHouseSinkConfig, InfluxDbSinkConfig,
    RedisSinkConfig, GcsSinkConfig, AzureBlobSinkConfig, WebSocketSinkConfig,
    ElasticsearchSinkConfig,
]
for _cls in _SINK_CONFIG_CLASSES:
    _cls.model_rebuild()


# ── Alert Rules ────────────────────────────────────────────────────────────


class AlertRuleConfig(BaseModel):
    name: str = ""
    condition: str
    action: Literal["webhook", "email"]
    webhook_url: str | None = None
    email_to: str | None = None
    subject: str = "TRAM Alert: {pipeline}"
    cooldown_seconds: int = 300
    cron: str | None = None
    timezone: str | None = None

    @model_validator(mode="after")
    def check_target(self) -> AlertRuleConfig:
        if self.action == "webhook" and not self.webhook_url:
            raise ValueError("webhook_url required when action=webhook")
        if self.action == "email" and not self.email_to:
            raise ValueError("email_to required when action=email")
        if self.timezone is not None:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
                raise ValueError(
                    f"invalid alert timezone {self.timezone!r}: {exc}"
                ) from exc
        if self.cron is not None:
            from apscheduler.triggers.cron import CronTrigger

            tz = ZoneInfo(self.timezone) if self.timezone is not None else None
            try:
                CronTrigger.from_crontab(self.cron.strip(), timezone=tz)
            except ValueError as exc:
                raise ValueError(
                    f"invalid alert cron expression {self.cron!r}: {exc}"
                ) from exc
        return self


# ── Pipeline (top-level) ───────────────────────────────────────────────────


class WorkersConfig(BaseModel):
    count: int | Literal["all"] | None = None
    worker_ids: list[str] | None = Field(
        default=None,
        alias="list",
        validation_alias=AliasChoices("list", "worker_ids"),
        serialization_alias="list",
    )

    @model_validator(mode="after")
    def validate_workers(self) -> WorkersConfig:
        if self.count is not None and self.worker_ids is not None:
            raise ValueError("workers.count and workers.list are mutually exclusive")
        if isinstance(self.count, int) and self.count < 1:
            raise ValueError("workers.count must be >= 1")
        if self.worker_ids is not None:
            if not self.worker_ids:
                raise ValueError("workers.list must not be empty")
            if len(self.worker_ids) != len(set(self.worker_ids)):
                raise ValueError("workers.list must not contain duplicate worker IDs")
        return self


class KubernetesServiceConfig(BaseModel):
    enabled: bool = True
    service_type: Literal["NodePort", "LoadBalancer", "ClusterIP"] = "NodePort"
    node_port: int | None = None
    port: int | None = None          # Service port (defaults per protocol if omitted)
    target_port: int | None = None   # Container port (defaults to source port if omitted)
    load_balancer_ip: str | None = None
    annotations: dict[str, str] = Field(default_factory=dict)
    service_name: str = ""

    @field_validator("service_name")
    @classmethod
    def validate_service_name(cls, value: str) -> str:
        import re

        if not value:
            return value
        if len(value) > 63:
            raise ValueError("kubernetes.service_name must be 63 characters or fewer")
        if not re.match(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", value):
            raise ValueError(
                "kubernetes.service_name must be a valid DNS-1123 label "
                "(lowercase alphanumeric or '-', start/end alphanumeric)"
            )
        return value

    @model_validator(mode="after")
    def validate_node_port(self) -> KubernetesServiceConfig:
        if self.service_type != "NodePort" and self.node_port is not None:
            raise ValueError("kubernetes.node_port is only valid when service_type=NodePort")
        if self.node_port is not None and not (30000 <= self.node_port <= 32767):
            raise ValueError("kubernetes.node_port must be between 30000 and 32767")
        if self.load_balancer_ip is not None and self.service_type != "LoadBalancer":
            raise ValueError("kubernetes.load_balancer_ip is only valid when service_type=LoadBalancer")
        return self


class DeliveryContractConfig(BaseModel):
    """Delivery contract (V18-01 §9, frozen pipeline YAML field).

    ``legacy`` (the default) is exactly today's behavior — no additional
    checks and no new guarantees. ``strict`` requires tier-declared sinks,
    durable source replay identity, and a batch schedule (stream dispatch
    carries no attempt identity yet); enforced by
    ``PipelineConfig.check_delivery_contract``.
    """

    contract: Literal["legacy", "strict"] = "legacy"


def _sink_delivery_capability(sink_type: str) -> SinkCapability | None:
    """Resolve a registered sink's declared ``delivery_capability``.

    Returns None when the sink is not registered or declares no capability —
    both count as undeclared under ``delivery.contract: strict`` (V18-01 §6:
    an unknown custom plugin with ``delivery_capability = None`` is rejected;
    a capability is never guessed).
    """
    import tram.connectors  # noqa: F401  — populate the registry (built-ins)
    from tram.core.exceptions import PluginNotFoundError
    from tram.registry.registry import get_sink

    try:
        cls = get_sink(sink_type)
    except PluginNotFoundError:
        return None
    return getattr(cls, "delivery_capability", None)


def _source_replay_identity_problem(pipeline: PipelineConfig) -> str | None:
    """Report why a strict pipeline's source lacks durable replay identity.

    Returns None when identity is provable, otherwise a documented reason.
    The V18-01 §7 replay-identity matrix is the authority: Kafka units are
    ``{cluster}/{topic}/{partition}`` with a committed-offset frontier
    (epoch-fenced); AMQP identity is ``{queue}/{producer message ID}`` and
    requires ``require_message_id: true`` (the connector returns None
    identity without message IDs); every other connector must implement
    ``source_unit_id()`` itself. Rejection is conservative — only what is
    demonstrably absent is rejected.
    """
    source = pipeline.source
    if source.type == "kafka":
        # Epoch-fenced topic/partition/offset frontier (§7) — identity present.
        return None
    if source.type == "amqp":
        if not getattr(source, "require_message_id", False):
            return (
                "amqp source requires require_message_id: true for durable "
                "replay identity — without producer message IDs "
                "source_unit_id() returns None (V18-01 §7)"
            )
        return None
    import tram.connectors  # noqa: F401  — populate the registry (built-ins)
    from tram.core.exceptions import PluginNotFoundError
    from tram.interfaces.base_source import BaseSource
    from tram.registry.registry import get_source

    try:
        cls = get_source(source.type)
    except PluginNotFoundError:
        return (
            f"source '{source.type}' is not a registered connector and "
            "declares no durable replay identity — strict requires a "
            "source_unit_id-style identity (V18-01 §7)"
        )
    if cls.source_unit_id is not BaseSource.source_unit_id:
        return None
    return (
        f"source '{source.type}' does not provide durable replay identity "
        "(no source_unit_id() implementation) — strict requires a "
        "source_unit_id-style identity (V18-01 §7)"
    )


class PipelineConfig(BaseModel):
    version: str = "1"

    # Pipeline metadata
    name: str
    description: str = ""
    enabled: bool = True

    # Delivery contract (V18-01 §9, frozen). `legacy` (default) is exactly
    # today's behavior; `strict` requires tier-declared sinks, durable source
    # replay identity, and a batch schedule — stream dispatch carries no
    # attempt identity yet (enforced at validation by
    # check_delivery_contract, shared by `tram validate` and API
    # registration).
    delivery: DeliveryContractConfig = Field(default_factory=DeliveryContractConfig)

    # Execution
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    source: SourceConfig
    serializer_in: SerializerConfig
    transforms: list[TransformConfig] = Field(default_factory=list)
    serializer_out: SerializerConfig | None = None  # None → defaults to json at runtime
    sinks: list[SinkConfig] = Field(default_factory=list, min_length=0)

    # Backward compat: singular `sink` auto-wrapped into `sinks`
    sink: SinkConfig | None = Field(default=None, exclude=True)

    # Dead-letter queue
    dlq: SinkConfig | None = None

    # Rate limiting
    # gt=0: a zero/negative value would divide by zero inside the token-bucket
    # limiter (historical A5) — reject it at validation, not at runtime.
    rate_limit_rps: float | None = Field(default=None, gt=0)

    # Parallelism
    thread_workers: int = Field(default=1, ge=1)   # intra-node worker threads per pipeline run
    process_workers: int = Field(default=1, ge=1, le=32)  # multi-process sharded batch workers
    pipelined_io: bool = False     # 3-stage Reader -> Transform/Serde -> SinkWriter I/O overlap
    parallel_sinks: bool = False   # fan-out sink writes concurrently
    # Validated same-schema Protobuf passthrough (v1.7.0 pilot B). Opt-in and
    # default-off: eligible pipelines transport validated Protobuf frames
    # end-to-end without the dictionary round trip, preserving the original
    # message bytes. Byte-preservation caveat: unknown-field retention and
    # encoding details may differ from today's dictionary round trip even when
    # known-field values match. Ineligible configurations are rejected at
    # registration with every unmet condition listed.
    protobuf_passthrough: bool = Field(
        default=False,
        description=(
            "Opt-in validated same-schema Protobuf passthrough. Eligible "
            "pipelines transport validated Protobuf frames end-to-end without "
            "the dictionary round trip, preserving the original message bytes. "
            "Caveat: unknown-field retention and encoding details may differ "
            "from today's dictionary round trip even when known-field values "
            "match. Registration rejects ineligible pipelines, listing every "
            "unmet condition. Batch pipelines only — stream pipelines always "
            "use the dictionary path (the micro-batch flush buffer is "
            "unsupported by passthrough) with a runtime WARNING."
        ),
    )
    workers: WorkersConfig | None = None
    kubernetes: KubernetesServiceConfig | None = None

    # Batch size cap (max records to process per batch run; None = unlimited).
    # gt=0: a zero value would silently mean "unlimited" (the executor treats
    # falsy batch_size as no cap); reject it at validate time (review §2.14).
    batch_size: int | None = Field(default=None, gt=0)
    record_chunk_size: int | None = Field(default=None, gt=0)

    # Run gc.collect() plus best-effort heap trim after each batch run. Defaults
    # to True so batch runs reclaim transient heap on shared workers (GH #16);
    # opt out explicitly with `post_batch_cleanup: false`.
    post_batch_cleanup: bool = True

    # Stateful transform state persistence (F.1 §3.2c): in stream mode, PUT the
    # pipeline's transform-state blob at most every N seconds, timed with the
    # chunk loop (no extra thread). 0 (default) = off — streams then persist
    # state only at run end (graceful stop). Bounds a D.2 redispatch's loss to
    # one persist interval. Only meaningful for pipelines with stateful
    # transforms; ignored otherwise.
    state_persist_interval_s: float = Field(0, ge=0)

    # Stream micro-batching (GH #78): buffer stream records and flush to sinks
    # per batch (record threshold OR flush interval, mirroring kafka
    # max_poll_records) instead of one serialized sink write per message.
    # Defaults come from the environment (TRAM_STREAM_FLUSH_RECORDS /
    # TRAM_STREAM_FLUSH_INTERVAL_SECONDS); these fields override them per
    # pipeline. stream_flush_records: 1 restores the pre-v1.6.0 per-message
    # flush; stream_flush_interval_s: 0 disables the interval trigger.
    # ge=1 / ge=0: a zero record threshold would mean "flush every chunk" and
    # a negative interval would break the time math — reject at validate time.
    stream_flush_records: int | None = Field(default=None, ge=1)
    stream_flush_interval_s: float | None = Field(default=None, ge=0)

    # Error handling
    on_error: Literal["continue", "abort", "retry", "dlq"] = "continue"
    # ge=0: negative counts/delays would fail at runtime (range()/sleep());
    # reject them at validate time (review §2.14).
    retry_count: int = Field(default=3, ge=0)
    retry_delay_seconds: int = Field(default=10, ge=0)

    # Alert rules
    alerts: list[AlertRuleConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_on_error_dlq(self) -> PipelineConfig:
        if self.on_error == "dlq" and self.dlq is None:
            raise ValueError("on_error='dlq' requires a 'dlq' sink to be configured")
        if self.kubernetes is not None and self.kubernetes.enabled:
            _push_sources = {"webhook", "prometheus_rw", "syslog", "snmp_trap"}
            if self.source.type not in _push_sources:
                raise ValueError(
                    "kubernetes service provisioning is only supported for "
                    "push sources (webhook, prometheus_rw, syslog, snmp_trap)"
                )
            if self.schedule.type != "stream":
                raise ValueError(
                    "kubernetes service provisioning is only supported for stream pipelines"
                )
        return self

    @model_validator(mode="after")
    def check_asn1_split_path_chunking(self) -> PipelineConfig:
        """asn1 serializer_in.split_path without record_chunk_size silently
        no-ops: the sequential batch loop only calls parse_chunks when
        record_chunk_size is set, so require chunking explicitly (RCA #19)."""
        ser = self.serializer_in
        if ser.type == "asn1" and getattr(ser, "split_path", None) and not self.record_chunk_size:
            raise ValueError(
                "serializer_in.split_path requires record_chunk_size > 0 "
                "to chunk the record fan-out (the chunking bound applies on "
                "both sequential and threaded runs; threaded runs bound "
                "~2x thread_workers chunks in flight)"
            )
        return self

    @model_validator(mode="after")
    def apply_workers_default(self) -> PipelineConfig:
        if self.workers is None:
            if self.source.type in ("webhook", "prometheus_rw", "syslog", "snmp_trap"):
                self.workers = WorkersConfig(count="all")
            else:
                self.workers = WorkersConfig(count=1)
        return self

    @model_validator(mode="after")
    def check_meta_aware_transforms(self) -> PipelineConfig:
        """Mode gating for meta-aware transforms (GH #48 §2.5).

        Mirrors ``check_stateful_transforms``: transforms that read per-chunk
        runtime metadata (``inject_meta``) hold that metadata in a single
        shared instance field written immediately before each ``apply()``.
        With ``thread_workers > 1`` concurrent chunk threads race that
        write/read pair, so a record can be stamped with another file's
        source_filename. Sink-level uses are gated under the same rule: the
        executor builds per-sink transform instances once per run
        (``_build_sinks``) and those instances are shared across the chunk
        threads exactly like the top-level ones, so the race applies there
        too. ``parallel_sinks`` without ``thread_workers > 1`` remains safe —
        each sink's transform instances are only touched by that sink's own
        fan-out thread.
        """
        top_level_meta_aware = [
            t.type for t in self.transforms if t.type in _META_AWARE_TRANSFORM_TYPES
        ]
        if top_level_meta_aware and self.thread_workers > 1:
            raise ValueError(
                "meta-aware transforms cannot be used with thread_workers > 1: "
                "runtime metadata is written onto the shared transform instance "
                "before apply(), so concurrent chunk threads race it "
                f"({', '.join(top_level_meta_aware)})"
            )
        for sink in self.sinks:
            sink_meta_aware = [
                t_cfg.type for t_cfg in getattr(sink, "transforms", [])
                if t_cfg.type in _META_AWARE_TRANSFORM_TYPES
            ]
            if sink_meta_aware and self.thread_workers > 1:
                raise ValueError(
                    f"meta-aware transforms in sink '{sink.type}' cannot be "
                    "used with thread_workers > 1: runtime metadata is written "
                    "onto the shared per-sink transform instance before "
                    "apply(), so concurrent chunk threads race it "
                    f"({', '.join(sink_meta_aware)})"
                )
        return self

    @model_validator(mode="after")
    def check_stateful_transforms(self) -> PipelineConfig:
        """Mode gating for stateful transforms (design F.1 §6).

        Rejects: (a) stateful transforms while ``TRAM_STATEFUL_TRANSFORMS`` is
        off, (b) stateful transforms in sink-level ``transforms`` (they would
        fork state per sink), and (c) ``thread_workers > 1`` with stateful
        transforms (chunks process concurrently and possibly out of order, so
        ``v_now`` could pair with an older ``v_prev``). The broadcast-stream
        runtime guard is a later step (controller ``_start_stream``).
        """
        from tram.core.config import stateful_transforms_enabled

        def _sink_stateful() -> list[str]:
            found = []
            for sink in self.sinks:
                for t_cfg in getattr(sink, "transforms", []):
                    if t_cfg.type in _STATEFUL_TRANSFORM_TYPES:
                        found.append(t_cfg.type)
            return found

        top_level_stateful = [t.type for t in self.transforms if t.type in _STATEFUL_TRANSFORM_TYPES]

        if not stateful_transforms_enabled():
            offenders = top_level_stateful + _sink_stateful()
            if offenders:
                raise ValueError(
                    "stateful transforms disabled (TRAM_STATEFUL_TRANSFORMS=0): "
                    f"{', '.join(sorted(set(offenders)))}"
                )
        if top_level_stateful:
            if self.thread_workers > 1:
                raise ValueError(
                    "stateful transforms cannot be used with thread_workers > 1: "
                    "chunks process concurrently and possibly out of order, so a "
                    "counter sample can pair with an older previous value "
                    f"({', '.join(top_level_stateful)})"
                )
            if self.process_workers > 1:
                raise ValueError(
                    "stateful transforms cannot be used with process_workers > 1: "
                    "sharded worker processes cannot share ordered transform state "
                    f"({', '.join(top_level_stateful)})"
                )
        if self.process_workers > 1 and self.thread_workers > 1:
            raise ValueError(
                "process_workers > 1 cannot be combined with thread_workers > 1: "
                "choose either multi-process sharding or threaded chunk execution"
            )
        if _sink_stateful():
            raise ValueError(
                "stateful transforms are not allowed in sink-level transforms: "
                "per-sink transforms would fork state per sink "
                f"({', '.join(sorted(set(_sink_stateful())))})"
            )
        return self

    def uses_structured_window_keys(self) -> bool:
        return any(
            isinstance(t, WindowAggregateTransformConfig)
            and t.group_key_format == "structured_v2"
            for t in self.transforms
        )

    @model_validator(mode="after")
    def check_structured_window_keys(self) -> PipelineConfig:
        if not self.uses_structured_window_keys():
            return self
        # First supported scope: one full file per tick in a single-writer,
        # standalone JSON batch. Per-source publication can reset part counters,
        # so a glob/multiple source units is not safe with a run+part template.
        import re

        if (
            len(self.transforms) != 1
            or self.schedule.type not in ("manual", "interval")
            or self.source.type != "local"
            or self.serializer_in.type != "json"
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*",
                                getattr(self.source, "file_pattern", ""))
            or getattr(self.source, "recursive", False)
            or getattr(self.source, "mmap_chunk_bytes", None) is not None
            or getattr(self.source, "move_after_read", None)
            or getattr(self.source, "delete_after_read", False)
            or getattr(self.source, "skip_processed", False)
            or self.record_chunk_size is not None
            or self.batch_size is not None
            or self.thread_workers != 1 or self.process_workers != 1
            or self.pipelined_io or self.parallel_sinks
            or (self.workers is not None and (self.workers.count != 1 or self.workers.worker_ids is not None))
            or self.delivery.contract != "legacy"
            or self.on_error != "abort" or self.dlq is not None
            or self.serializer_out is not None and self.serializer_out.type != "json"
            or len(self.sinks) != 1
            or self.sinks[0].type != "local"
            or getattr(self.sinks[0], "filename_template", "") != "{run_id}_{part}.json"
            or getattr(self.sinks[0], "transforms", [])
            or getattr(self.sinks[0], "condition", None)
            or getattr(self.sinks[0], "circuit_breaker_threshold", 0)
            or (
                getattr(self.sinks[0], "serializer_out", None) is not None
                and self.sinks[0].serializer_out.type != "json"
            )
        ):
            raise ValueError(
                "structured_v2 window keys require a standalone full-file local JSON "
                "manual/interval batch, exactly one window transform and local JSON sink, "
                "on_error: abort, one exact nonrecursive input filename, sink filename_template "
                "'{run_id}_{part}.json', no source retirement, chunk splitting or distributed delivery"
            )
        return self

    @field_validator("name")
    @classmethod
    def name_slug(cls, v: str) -> str:
        import re
        if not re.match(r"^[a-zA-Z0-9_-]+$", v):
            raise ValueError(
                f"Pipeline name '{v}' must contain only alphanumeric characters, hyphens, or underscores"
            )
        return v

    @model_validator(mode="after")
    def normalise_sinks(self) -> PipelineConfig:
        """Accept legacy `sink: ...` and wrap it in `sinks` list."""
        if self.sink is not None and not self.sinks:
            self.sinks = [self.sink]
        if not self.sinks:
            raise ValueError("At least one sink must be configured (use 'sinks:' list or 'sink:')")
        default_ser = self.serializer_out or JsonSerializerConfig(type="json")
        # Paginated REST emits several payloads. A JSON Local sink must write
        # each separately; the legacy second-resolution name can overwrite
        # earlier pages while still reporting every record as written. Only
        # resolve the default for a genuinely omitted template, before a full
        # model_dump erases that distinction. Multiple Local destinations or a
        # Local DLQ may alias the same path, so leave those configurations
        # explicit rather than guessing at destination identity.
        safe_local_default = (
            isinstance(self.source, RestSourceConfig)
            and self.source.paginate
            and sum(sink.type == "local" for sink in self.sinks) == 1
            and (self.dlq is None or self.dlq.type != "local")
        )
        for index, sink in enumerate(self.sinks):
            if sink.type not in ("local", "sftp"):
                continue
            effective_ser = sink.serializer_out or default_ser
            if effective_ser.type == "json":
                if any(
                    getattr(sink, field_name) is not None
                    for field_name in ("max_records", "max_time", "max_bytes")
                ):
                    raise ValueError(
                        f"{sink.type} sink with serializer_out=json does not support "
                        "max_records/max_time/max_bytes; use file_mode=single"
                    )
                if (
                    safe_local_default
                    and isinstance(sink, LocalSinkConfig)
                    and "filename_template" not in sink.model_fields_set
                ):
                    # A copy preserves the caller's nested model and records
                    # the chosen template in an exclude_unset dump as well.
                    resolved = sink.model_copy(update={
                        "file_mode": "single",
                        "filename_template": "{pipeline}_{run_id}_{part}.bin",
                    })
                    self.sinks[index] = resolved
                    if self.sink is sink:
                        self.sink = resolved
                else:
                    sink.file_mode = "single"
        return self

    @model_validator(mode="after")
    def check_protobuf_passthrough_eligibility(self) -> PipelineConfig:
        """Reject pipelines that opt into ``protobuf_passthrough`` but are not
        eligible (v1.7.0 pilot B), listing EVERY unmet condition.

        Runs at registration/load (the router wraps the ConfigError as a 400).
        The predicate is re-checked at run start too; a runtime re-check
        failure falls back to the existing dictionary path with one WARNING —
        this gate makes the unsupported configuration a validation error
        instead of a silent no-op.
        """
        if not self.protobuf_passthrough:
            return self
        from tram.pipeline.protobuf_passthrough import protobuf_passthrough_reasons

        reasons = protobuf_passthrough_reasons(self)
        if reasons:
            raise ValueError(
                "protobuf_passthrough is not supported for this pipeline: "
                + "; ".join(reasons)
            )
        return self

    @model_validator(mode="after")
    def check_delivery_contract(self) -> PipelineConfig:
        """Enforce ``delivery.contract: strict`` (V18-01 §6/§7/§9).

        ``legacy`` (the default) is exactly today's behavior — no additional
        checks. ``strict`` is enforced at validation time so both ``tram
        validate`` and API registration (they share
        ``PipelineConfig.model_validate``) reject non-compliant pipelines:

        - every configured sink must declare a ``delivery_capability`` —
          undeclared built-in or custom sinks are rejected with a capability
          error (a capability is never guessed);
        - the source must provide durable replay identity (Kafka and
          connectors implementing ``source_unit_id()`` do; AMQP additionally
          requires ``require_message_id: true``; sources where identity is
          demonstrably absent are rejected);

        Every unmet condition is listed in the error.
        """
        if self.delivery.contract != "strict":
            return self

        problems: list[str] = []

        if self.schedule.type == "stream":
            problems.append(
                "schedule.type 'stream' is not supported under "
                "delivery.contract: strict — stream dispatch carries no "
                "attempt/run identity, so a strict stream run could never "
                "checkpoint or acknowledge (units would stay "
                "checkpoint-pending forever and the run would never "
                "complete; on restart everything would re-read). Strict "
                "delivery is batch-schedule only until stream dispatch "
                "carries attempt identity"
            )

        for sink in self.sinks:
            if _sink_delivery_capability(sink.type) is None:
                problems.append(
                    f"sink '{sink.type}' does not declare a "
                    "delivery_capability — strict delivery requires a "
                    "tier-declared sink; undeclared built-in or custom sinks "
                    "are rejected (V18-01 §6)"
                )

        identity_problem = _source_replay_identity_problem(self)
        if identity_problem is not None:
            problems.append(identity_problem)

        if problems:
            raise ValueError(
                "delivery.contract: strict requires: " + "; ".join(problems)
            )
        return self


class PipelineFile(BaseModel):
    """Top-level YAML wrapper — the 'pipeline:' key."""

    version: str = "1"
    pipeline: PipelineConfig
