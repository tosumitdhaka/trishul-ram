"""Regression tests for Q12: database credential redaction in exceptions and startup logs."""

from __future__ import annotations

import dataclasses
import logging
from unittest.mock import patch

import pytest

from tram.persistence.db import _build_engine, _redact_db_url, redact_db_text


class TestRedactDbUrlHelper:
    def test_redacts_standard_postgres_and_mysql_urls(self):
        pg = "postgresql://tram_user:SuperSecret123@db.prod.internal:5432/tram"
        redacted_pg = _redact_db_url(pg)
        assert "SuperSecret123" not in redacted_pg
        assert "***" in redacted_pg
        assert "tram_user" in redacted_pg
        assert "db.prod.internal" in redacted_pg

        my = "mysql+pymysql://root:MyPass!@10.0.0.5:3306/tram"
        redacted_my = _redact_db_url(my)
        assert "MyPass!" not in redacted_my
        assert "***" in redacted_my

    def test_redacts_unescaped_at_in_password_with_valid_port(self):
        url = "postgresql://admin:p@ssword@db.host:5432/tram"
        redacted = _redact_db_url(url)
        assert "p@ssword" not in redacted
        assert "ssword" not in redacted
        assert redacted == "postgresql://admin:***@db.host:5432/tram"

        log_msg = f"could not connect to {url} after retry"
        sanitized = redact_db_text(log_msg)
        assert "p@ssword" not in sanitized
        assert "ssword" not in sanitized
        assert "postgresql://admin:***@db.host:5432/tram" in sanitized

    def test_redacts_malformed_url_with_special_chars_in_password(self):
        malformed = "postgresql://admin:p@ss:w%20rd@db.host:badport/tram"
        redacted = _redact_db_url(malformed)
        assert "p@ss:w%20rd" not in redacted
        assert "p@ss" not in redacted
        assert "***@" in redacted

    def test_redacts_empty_username_and_slash_in_password(self):
        empty_user = "postgresql://:secret_pw@db.host:5432/tram"
        redacted_empty = _redact_db_url(empty_user)
        assert "secret_pw" not in redacted_empty
        assert "***@db.host:5432/tram" in redacted_empty
        assert "secret_pw" not in redact_db_text(f"err: {empty_user}")

        slash_pw = "postgresql://admin:sec/ret/pw@db.host:5432/tram"
        redacted_slash = _redact_db_url(slash_pw)
        assert "sec/ret/pw" not in redacted_slash
        assert "ret/pw" not in redacted_slash
        assert redacted_slash == "postgresql://admin:***@db.host:5432/tram"
        assert "sec/ret" not in redact_db_text(f"err: {slash_pw}")

    @pytest.mark.parametrize(
        "param",
        [
            "password",
            "passwd",
            "pwd",
            "sslpassword",
            "token",
            "access_token",
            "secret",
            "apikey",
            "api_key",
            "API_KEY",
        ],
    )
    def test_redacts_sensitive_query_string_parameters(self, param):
        secret_val = "TopSecretQueryVal987"
        url = (
            f"postgresql://tram_user:authpass@db.host:5432/tram"
            f"?sslmode=require&{param}={secret_val}&application_name=tram"
        )
        redacted = _redact_db_url(url)
        assert "authpass" not in redacted
        assert secret_val not in redacted
        assert f"{param}=***" in redacted
        assert "sslmode=require" in redacted
        assert "application_name=tram" in redacted

        sanitized = redact_db_text(f"connect failed: {url}")
        assert secret_val not in sanitized
        assert "authpass" not in sanitized
        assert f"{param}=***" in sanitized

    def test_sqlite_urls_pass_through_unchanged(self):
        assert _redact_db_url("sqlite:///tmp/tram.db") == "sqlite:///tmp/tram.db"
        assert _redact_db_url("sqlite:///:memory:") == "sqlite:///:memory:"

    def test_redact_db_text_sanitizes_embedded_urls_in_messages(self):
        msg = (
            "connection failed for postgresql://svc:top_secret_pw@pg.local:5432/tram "
            "and fallback mysql://u2:other_secret@my.local/db"
        )
        sanitized = redact_db_text(msg)
        assert "top_secret_pw" not in sanitized
        assert "other_secret" not in sanitized
        assert "postgresql://svc:***@pg.local:5432/tram" in sanitized
        assert "mysql://u2:***@my.local/db" in sanitized


class TestBuildEngineRedaction:
    @pytest.mark.parametrize(
        "url,secret",
        [
            ("mysql+pymysql://admin:S3cr3tPass@localhost:3306/tram", "S3cr3tPass"),
            ("mariadb+pymysql://admin:p@ss:word%21@localhost/tram", "p@ss:word%21"),
            ("mysql://:emptyusersecret@localhost:3306/tram", "emptyusersecret"),
        ],
    )
    def test_mysql_runtime_error_never_contains_plaintext_password(self, url, secret):
        with pytest.raises(RuntimeError) as exc_info:
            _build_engine(url)
        msg = str(exc_info.value)
        assert "Unsupported database dialect" in msg
        assert secret not in msg
        assert "***" in msg

    def test_engine_creation_error_redacts_password(self):
        secret = "UltraSecretPgPass99"
        bad_url = f"postgresql://user:{secret}@db.example.com:notaport/tram"
        with pytest.raises(RuntimeError) as exc_info:
            _build_engine(bad_url)
        msg = str(exc_info.value)
        assert secret not in msg
        assert "***" in msg


class TestAppStartupRetryLogRedaction:
    def test_startup_retry_logs_never_leak_db_password(self, caplog, tmp_path):
        from tram.api.app import AppConfig, create_app

        secret = "StartupLogSecret42"
        leaking_url = f"postgresql://tram:{secret}@pg-primary.internal:5432/tram?sslpassword=SslSec99"

        def _failing_tram_db(*args, **kwargs):
            raise ConnectionError(f"could not connect to {leaking_url}")

        cfg = dataclasses.replace(
            AppConfig.from_env(),
            pipeline_dir=str(tmp_path),
            db_url=leaking_url,
        )

        with (
            patch("tram.persistence.db.TramDB", side_effect=_failing_tram_db),
            patch("time.sleep", return_value=None),
            caplog.at_level(logging.WARNING, logger="tram.api.app"),
        ):
            app = create_app(config=cfg)
            assert app.state.db is None

        warning_texts = [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert any("TramDB init attempt" in t for t in warning_texts)
        assert any("Could not initialise TramDB" in t for t in warning_texts)
        for text_msg in warning_texts:
            assert secret not in text_msg
            assert "SslSec99" not in text_msg
            if "pg-primary.internal" in text_msg:
                assert "***@" in text_msg
                assert "sslpassword=***" in text_msg
