"""Regression tests for Phase 5 Q15: Pipeline Pydantic model schema vs runtime parity."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tram.models.pipeline import (
    AvroSerializerConfig,
    AzureBlobSourceConfig,
    ClickHouseSinkConfig,
    InfluxDbSinkConfig,
    PrometheusRWSourceConfig,
    ProtobufSerializerConfig,
    S3SinkConfig,
    SnmpTrapSinkConfig,
    SqlSinkConfig,
)


class TestPipelineModelSchemaParityQ15:
    def test_clickhouse_sink_max_buffer_rows(self):
        cfg = ClickHouseSinkConfig(type="clickhouse", table="t", max_buffer_rows=50_000)
        assert cfg.max_buffer_rows == 50_000
        assert ClickHouseSinkConfig(type="clickhouse", table="t").max_buffer_rows == 100_000
        assert ClickHouseSinkConfig(type="clickhouse", table="t", max_buffer_rows=0).max_buffer_rows == 0
        with pytest.raises(ValidationError):
            ClickHouseSinkConfig(type="clickhouse", table="t", max_buffer_rows=-1)

    def test_prometheus_rw_max_decompressed_bytes(self):
        cfg = PrometheusRWSourceConfig(type="prometheus_rw", max_decompressed_bytes=16_777_216)
        assert cfg.max_decompressed_bytes == 16_777_216
        assert PrometheusRWSourceConfig(type="prometheus_rw").max_decompressed_bytes is None
        with pytest.raises(ValidationError):
            PrometheusRWSourceConfig(type="prometheus_rw", max_decompressed_bytes=0)

    def test_avro_schema_registry_credentials_and_env_url(self, monkeypatch):
        cfg = AvroSerializerConfig(
            type="avro",
            schema_registry_url="http://registry:8081",
            schema_registry_username="alice",
            schema_registry_password="secret",
        )
        assert cfg.schema_registry_username == "alice"
        assert cfg.schema_registry_password == "secret"

        monkeypatch.setenv("TRAM_SCHEMA_REGISTRY_URL", "http://env-registry:8081")
        env_cfg = AvroSerializerConfig(type="avro", schema_registry_subject="events-value")
        assert env_cfg.schema_registry_url is None

    def test_protobuf_schema_registry_credentials(self):
        cfg = ProtobufSerializerConfig(
            type="protobuf",
            schema_file="events.proto",
            message_class="Event",
            schema_registry_url="http://registry:8081",
            schema_registry_username="bob",
            schema_registry_password="pw",
        )
        assert cfg.schema_registry_username == "bob"
        assert cfg.schema_registry_password == "pw"

    def test_sql_sink_chunk_size(self):
        cfg = SqlSinkConfig(
            type="sql",
            connection_url="sqlite:///tmp.db",
            table="t",
            chunk_size=1000,
        )
        assert cfg.chunk_size == 1000
        assert SqlSinkConfig(type="sql", connection_url="sqlite:///tmp.db", table="t").chunk_size == 500
        with pytest.raises(ValidationError):
            SqlSinkConfig(type="sql", connection_url="sqlite:///tmp.db", table="t", chunk_size=0)

    def test_influxdb_sink_timeout_ms(self):
        cfg = InfluxDbSinkConfig(
            type="influxdb",
            url="http://localhost:8086",
            token="tok",
            org="org",
            bucket="b",
            measurement="m",
            timeout_ms=15_000,
        )
        assert cfg.timeout_ms == 15_000
        with pytest.raises(ValidationError):
            InfluxDbSinkConfig(
                type="influxdb",
                url="http://localhost:8086",
                token="tok",
                org="org",
                bucket="b",
                measurement="m",
                timeout_ms=0,
            )

    def test_s3_sink_timeouts(self):
        cfg = S3SinkConfig(type="s3", bucket="b", connect_timeout=5.5, read_timeout=30.0)
        assert cfg.connect_timeout == 5.5
        assert cfg.read_timeout == 30.0
        default_cfg = S3SinkConfig(type="s3", bucket="b")
        assert default_cfg.connect_timeout == 10.0
        assert default_cfg.read_timeout == 60.0
        with pytest.raises(ValidationError):
            S3SinkConfig(type="s3", bucket="b", connect_timeout=0)

    def test_azure_blob_source_copy_timeout_seconds(self):
        cfg = AzureBlobSourceConfig(
            type="azure_blob",
            container="c",
            copy_timeout_seconds=120.0,
        )
        assert cfg.copy_timeout_seconds == 120.0
        assert AzureBlobSourceConfig(type="azure_blob", container="c").copy_timeout_seconds == 60.0
        with pytest.raises(ValidationError):
            AzureBlobSourceConfig(type="azure_blob", container="c", copy_timeout_seconds=0)

    def test_snmp_trap_sink_enterprise_oid_alias_under_extra_forbid(self):
        cfg = SnmpTrapSinkConfig(
            type="snmp_trap",
            host="127.0.0.1",
            enterprise_oid="1.3.6.1.4.1.9999.0.1",
        )
        assert cfg.trap_oid == "1.3.6.1.4.1.9999.0.1"
        with pytest.raises(ValidationError):
            SnmpTrapSinkConfig(type="snmp_trap", host="127.0.0.1", unknown_key="nope")
