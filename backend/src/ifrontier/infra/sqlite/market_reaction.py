"""Schema owner for room-scoped market reaction explanation traces.

Kept in ``infra.sqlite`` so ``schema.init_schema`` can pre-create the table
without importing the service layer.  Read paths never create schema; old rooms
without the table return no rows until the next explicit schema initialisation.
"""
from __future__ import annotations

from typing import Any

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.schema_guard import (
    ReadyCache,
    SchemaNotInitializedError,
    declared_indexes,
    declared_tables,
    execute_ddl_atomic,
    execute_optional_indexes,
    in_transaction,
    missing_objects,
    split_table_index_statements,
)

__all__ = [
    "TRACE_TABLE",
    "ensure_schema",
    "init_market_reaction_schema",
]

TRACE_TABLE = "market_reaction_traces"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_reaction_traces (
    trace_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    role TEXT NOT NULL,
    agent_id TEXT,
    account_id TEXT,
    trigger_type TEXT,
    trigger_event_id TEXT,
    card_id TEXT,
    variant_id TEXT,
    guidance_id TEXT,
    noticed INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    received_json TEXT NOT NULL DEFAULT '{}',
    materials_json TEXT NOT NULL DEFAULT '[]',
    judgment_json TEXT NOT NULL DEFAULT '{}',
    orders_json TEXT NOT NULL DEFAULT '[]',
    fills_json TEXT NOT NULL DEFAULT '[]',
    failures_json TEXT NOT NULL DEFAULT '[]',
    extra_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mrt_account_time
    ON market_reaction_traces(account_id, created_at);
CREATE INDEX IF NOT EXISTS idx_mrt_variant_time
    ON market_reaction_traces(variant_id, created_at);
CREATE INDEX IF NOT EXISTS idx_mrt_role_time
    ON market_reaction_traces(role, created_at);
CREATE INDEX IF NOT EXISTS idx_mrt_guidance
    ON market_reaction_traces(guidance_id);
"""
_SCHEMA_TABLE_NAMES = declared_tables(_SCHEMA_SQL)
_SCHEMA_INDEX_NAMES = declared_indexes(_SCHEMA_SQL)
_TABLE_STATEMENTS, _BASE_INDEX_STATEMENTS = split_table_index_statements(_SCHEMA_SQL)
_INDEX_STATEMENTS: dict[str, str] = {}
for _statement in _BASE_INDEX_STATEMENTS:
    for _name in declared_indexes(_statement):
        _INDEX_STATEMENTS[_name] = _statement
_REQUIRED_INDEX_NAMES = tuple(_INDEX_STATEMENTS)
_READY_CACHE = ReadyCache()


def ensure_schema(*, readonly: bool = False, force: bool = False) -> None:
    """Create/verify the trace tables without committing a caller transaction."""
    conn = get_connection()
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                TRACE_TABLE,
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="init_market_reaction_schema()",
                readonly=True,
            )
        return
    if not force and _READY_CACHE.contains(conn):
        return
    missing_tables, missing_indexes = missing_objects(
        conn, _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES
    )
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                TRACE_TABLE,
                missing_tables,
                in_transaction=True,
                migration="init_market_reaction_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = missing_objects(
            conn, _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES
        )
    if missing_indexes:
        execute_optional_indexes(conn, _INDEX_STATEMENTS, missing_indexes)
    missing_tables, missing_indexes = missing_objects(
        conn, _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES
    )
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def init_market_reaction_schema() -> None:
    ensure_schema(force=True)
