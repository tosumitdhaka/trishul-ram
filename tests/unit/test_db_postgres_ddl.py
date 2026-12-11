"""Regression tests for Q1: PostgreSQL-compatible DDL & migration in _create_tables."""

from __future__ import annotations

import re
from contextlib import contextmanager
from unittest.mock import MagicMock

from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql

from tram.persistence.db import TramDB, _create_tables


def _capture_pg_migration_sql(*, dup_groups: int) -> list[str]:
    """Run _create_tables against a mock PostgreSQL engine and capture all SQL."""
    executed: list[str] = []

    class _FakeResult:
        def __init__(self, sql_str: str) -> None:
            self._sql = sql_str

        def scalar(self):
            if "FROM pipeline_versions" in self._sql and "HAVING COUNT(*) > 1" in self._sql:
                return dup_groups
            return 0

        def fetchone(self):
            return None

        def fetchall(self):
            return []

    class _FakeConn:
        def execute(self, stmt, params=None):
            compiled = str(stmt.compile(dialect=postgresql.dialect()))
            executed.append(compiled)
            return _FakeResult(compiled)

    fake_engine = MagicMock()
    fake_engine.dialect = postgresql.dialect()

    @contextmanager
    def _begin():
        yield _FakeConn()

    fake_engine.begin = _begin
    _create_tables(fake_engine)
    return executed


class TestPostgresDDLCompatibility:
    def test_pg_dup_probe_has_explicit_subquery_alias(self):
        sqls = _capture_pg_migration_sql(dup_groups=0)
        probe_sqls = [
            s for s in sqls if "HAVING COUNT(*) > 1" in s and "pipeline_versions" in s
        ]
        assert len(probe_sqls) == 1
        probe = probe_sqls[0]
        assert re.search(r"\)\s+AS\s+dup_groups\b", probe, re.IGNORECASE), (
            f"PostgreSQL requires an alias on FROM (...) subquery; got: {probe}"
        )

    def test_pg_dedup_update_and_delete_are_valid_standard_sql(self):
        sqls = _capture_pg_migration_sql(dup_groups=2)
        update_sqls = [
            s for s in sqls if s.lstrip().upper().startswith("UPDATE PIPELINE_VERSIONS")
        ]
        delete_sqls = [
            s for s in sqls if s.lstrip().upper().startswith("DELETE FROM PIPELINE_VERSIONS")
        ]
        assert len(update_sqls) == 1
        assert len(delete_sqls) == 1

        upd = update_sqls[0]
        # Must NOT have the broken ungrouped `p.id AS pid ... GROUP BY p.name, p.version`
        assert "GROUP BY" not in upd.upper()
        # Must use standard ROW_NUMBER() + EXISTS + explicit subquery alias
        assert "ROW_NUMBER()" in upd.upper()
        assert "EXISTS" in upd.upper()
        assert re.search(r"\)\s+AS\s+ranked\b", upd, re.IGNORECASE)

        dele = delete_sqls[0]
        assert "ROW_NUMBER()" in dele.upper()
        assert re.search(r"\)\s+AS\s+ranked\b", dele, re.IGNORECASE)

        # No FROM (...) subquery anywhere in _create_tables may lack an alias
        for s in sqls:
            for m in re.finditer(r"FROM\s*\(", s, re.IGNORECASE):
                # Find matching closing paren
                depth = 0
                pos = m.end() - 1
                end_pos = -1
                for i in range(pos, len(s)):
                    if s[i] == "(":
                        depth += 1
                    elif s[i] == ")":
                        depth -= 1
                        if depth == 0:
                            end_pos = i
                            break
                assert end_pos != -1
                tail = s[end_pos + 1 :].lstrip()
                assert re.match(r"^(?:AS\s+)?[A-Za-z_][A-Za-z0-9_]*\b", tail, re.IGNORECASE), (
                    f"Unaliased FROM (...) subquery in SQL: {s}"
                )

    def test_sqlite_dedup_transfers_active_flag_from_older_duplicate(self, tmp_path):
        db_file = tmp_path / "legacy_dup_active.db"
        url = f"sqlite:///{db_file}"
        raw_eng = create_engine(url, connect_args={"check_same_thread": False})
        with raw_eng.begin() as conn:
            conn.execute(text("""
                CREATE TABLE pipeline_versions (
                    id          TEXT PRIMARY KEY NOT NULL,
                    name        TEXT NOT NULL,
                    version     INTEGER NOT NULL,
                    yaml_text   TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    is_active   INTEGER NOT NULL DEFAULT 1
                )
            """))
            # Older duplicate is active; newer duplicate is inactive
            conn.execute(text("""
                INSERT INTO pipeline_versions (id, name, version, yaml_text, created_at, is_active)
                VALUES
                    ('id-old', 'pipe-a', 1, 'old-yaml', '2026-01-01T00:00:00+00:00', 1),
                    ('id-new', 'pipe-a', 1, 'new-yaml', '2026-01-02T00:00:00+00:00', 0),
                    ('id-b1',  'pipe-b', 1, 'b-old',    '2026-01-01T00:00:00+00:00', 0),
                    ('id-b2',  'pipe-b', 1, 'b-new',    '2026-01-02T00:00:00+00:00', 0)
            """))
        raw_eng.dispose()

        # Boot TramDB — must deduplicate cleanly and transfer is_active=1 to id-new
        db = TramDB(url=url)
        with db._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT id, name, version, is_active FROM pipeline_versions ORDER BY name")
            ).mappings().fetchall()
        assert len(rows) == 2
        by_name = {r["name"]: r for r in rows}
        assert by_name["pipe-a"]["id"] == "id-new"
        assert by_name["pipe-a"]["is_active"] == 1
        assert by_name["pipe-b"]["id"] == "id-b2"
        assert by_name["pipe-b"]["is_active"] == 0

        # Idempotent across repeated boots
        db2 = TramDB(url=url)
        with db2._engine.connect() as conn:
            rows2 = conn.execute(
                text("SELECT id, name, is_active FROM pipeline_versions ORDER BY name")
            ).mappings().fetchall()
        assert [(r["id"], r["is_active"]) for r in rows2] == [("id-new", 1), ("id-b2", 0)]
