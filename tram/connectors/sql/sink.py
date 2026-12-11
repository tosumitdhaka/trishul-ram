"""SQL sink connector — inserts/upserts records via SQLAlchemy."""
from __future__ import annotations

import json
import logging
import threading

try:
    import orjson
except ImportError:  # pragma: no cover
    orjson = None  # type: ignore[assignment]

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


def _loads_json(data: bytes):
    if orjson is not None:
        return orjson.loads(data)
    return json.loads(data.decode())


@register_sink("sql")
class SqlSink(BaseSink):
    """Insert or upsert records into a relational database table.

    Config keys:
        connection_url  (str, required)    SQLAlchemy connection URL
        table           (str, required)    Target table name
        mode            (str, default "insert")  "insert" or "upsert"
        upsert_keys     (list[str], default [])   Conflict keys for upsert
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.connection_url: str = config["connection_url"]
        self.table_name: str = config["table"]
        self.mode: str = config.get("mode", "insert")
        self.upsert_keys: list[str] = config.get("upsert_keys", [])
        self.chunk_size: int = max(1, int(config.get("chunk_size", 500)))
        self._lock = threading.Lock()
        self._engine = None
        self._table = None

    def _dispose_unlocked(self) -> None:
        engine = self._engine
        self._engine = None
        self._table = None
        if engine is not None:
            try:
                engine.dispose()
            except Exception as exc:
                logger.warning("SQL engine dispose failed", extra={"error": str(exc)})

    def _get_engine_and_table_unlocked(self, create_engine, MetaData, Table):
        if self._engine is None:
            try:
                self._engine = create_engine(self.connection_url)
            except Exception as exc:
                raise SinkError(f"SQL engine creation failed: {exc}") from exc
        if self._table is None:
            meta_obj = MetaData()
            self._table = Table(self.table_name, meta_obj, autoload_with=self._engine)
        return self._engine, self._table

    def _execute_write(self, engine, table, records: list[dict], pg_insert, sqlite_insert) -> None:
        dialect = engine.dialect.name
        with engine.connect() as conn:
            for i in range(0, len(records), self.chunk_size):
                chunk = records[i : i + self.chunk_size]
                if self.mode == "upsert" and self.upsert_keys:
                    if dialect == "postgresql":
                        stmt = pg_insert(table).values(chunk)
                        update_cols = {
                            c.name: c
                            for c in stmt.excluded
                            if c.name not in self.upsert_keys
                        }
                        if update_cols:
                            stmt = stmt.on_conflict_do_update(
                                index_elements=self.upsert_keys,
                                set_=update_cols,
                            )
                        else:
                            stmt = stmt.on_conflict_do_nothing(
                                index_elements=self.upsert_keys,
                            )
                    elif dialect == "sqlite":
                        stmt = sqlite_insert(table).values(chunk)
                        update_cols = {
                            c.name: c
                            for c in stmt.excluded
                            if c.name not in self.upsert_keys
                        }
                        if update_cols:
                            stmt = stmt.on_conflict_do_update(
                                index_elements=self.upsert_keys,
                                set_=update_cols,
                            )
                        else:
                            stmt = stmt.on_conflict_do_nothing(
                                index_elements=self.upsert_keys,
                            )
                    elif dialect in ("mysql", "mariadb"):
                        from sqlalchemy.dialects.mysql import insert as mysql_insert

                        stmt = mysql_insert(table).values(chunk)
                        update_cols = {
                            c.name: stmt.inserted[c.name]
                            for c in table.columns
                            if c.name not in self.upsert_keys
                        }
                        if update_cols:
                            stmt = stmt.on_duplicate_key_update(**update_cols)
                    else:
                        raise SinkError(
                            f"SQL sink upsert is not supported for dialect '{dialect}'"
                        )
                else:
                    stmt = table.insert().values(chunk)
                conn.execute(stmt)
            conn.commit()

    def write(self, data: bytes, meta: dict) -> None:
        try:
            from sqlalchemy import MetaData, Table, create_engine
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        except ImportError as exc:
            raise SinkError(
                "SQL sink requires sqlalchemy — install with: pip install tram[sql]"
            ) from exc
        try:
            records = _loads_json(data)
        except Exception as exc:
            raise SinkError(f"SQL sink: failed to parse input JSON: {exc}") from exc
        if not records:
            return

        with self._lock:
            had_cached = self._engine is not None
            try:
                engine, table = self._get_engine_and_table_unlocked(
                    create_engine, MetaData, Table
                )
                self._execute_write(engine, table, records, pg_insert, sqlite_insert)
            except SinkError:
                raise
            except Exception as exc:
                if not had_cached:
                    self._dispose_unlocked()
                    raise SinkError(f"SQL insert failed: {exc}") from exc
                logger.warning(
                    "SQL sink write failed on cached engine; reconnecting once",
                    extra={"table": self.table_name, "error": str(exc)},
                )
                self._dispose_unlocked()
                try:
                    engine, table = self._get_engine_and_table_unlocked(
                        create_engine, MetaData, Table
                    )
                    self._execute_write(engine, table, records, pg_insert, sqlite_insert)
                except SinkError:
                    raise
                except Exception as exc2:
                    self._dispose_unlocked()
                    raise SinkError(f"SQL insert failed: {exc2}") from exc2

            logger.info(
                "SQL sink inserted rows",
                extra={"table": self.table_name, "rows": len(records)},
            )

    def close(self) -> None:
        """Dispose the cached SQLAlchemy engine cleanly. Idempotent."""
        with self._lock:
            self._dispose_unlocked()
