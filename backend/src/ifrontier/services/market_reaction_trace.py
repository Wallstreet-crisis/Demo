"""Queryable explanation records for cheap bot / market-maker reactions.

One row answers: what did the agent receive, did it notice, which *visible*
materials did it use, what was its judgment and why, which orders were
submitted, which fills actually happened in the matching engine, and which
failures (cash / position / inventory / liquidity / market session) stopped it.

Traces are room-database rows (``market_reaction_traces``), so they are scoped
to one room and survive a process restart.  Hidden truth, writer risk rolls and
future plot fields are never written here; callers only pass reader-visible
material plus their own deterministic state.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite import schema_guard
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

_log = get_logger(__name__)

TRACE_TABLE = "market_reaction_traces"
ROLE_TRADER = "trader"
ROLE_MARKET_MAKER = "market_maker"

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
_INDEX_STATEMENTS: Dict[str, str] = {}
for _statement in _BASE_INDEX_STATEMENTS:
    for _name in declared_indexes(_statement):
        _INDEX_STATEMENTS[_name] = _statement
_REQUIRED_INDEX_NAMES = tuple(_INDEX_STATEMENTS)
_READY_CACHE = ReadyCache()


def _now_iso(now: Any = None) -> str:
    if now is None:
        from ifrontier.services.game_time import economic_now

        dt = economic_now()
    elif isinstance(now, datetime):
        dt = now
    else:
        raw = str(now).strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else None, ensure_ascii=False, default=str)


def _json_load(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def ensure_trace_schema(*, readonly: bool = False, force: bool = False) -> None:
    """Create/verify the trace tables without committing a caller transaction.

    Read paths (``get_trace``/``list_traces``) call this with
    ``readonly=True``: an old room without the table returns no rows rather
    than creating schema or mutating state.
    """
    conn = get_connection()
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                TRACE_TABLE,
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="init_market_reaction_trace_schema()",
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
                migration="init_market_reaction_trace_schema()",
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


def init_market_reaction_trace_schema() -> None:
    ensure_trace_schema(force=True)


def record_trace(
    *,
    role: str,
    agent_id: Optional[str] = None,
    account_id: Optional[str] = None,
    trigger_type: str = "",
    trigger_event_id: str = "",
    card_id: str = "",
    variant_id: str = "",
    guidance_id: str = "",
    noticed: bool = False,
    outcome: str = "",
    received: Optional[Dict[str, Any]] = None,
    materials: Optional[List[Any]] = None,
    judgment: Optional[Dict[str, Any]] = None,
    orders: Optional[List[Any]] = None,
    fills: Optional[List[Any]] = None,
    failures: Optional[List[Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
    now: Any = None,
    trace_id: Optional[str] = None,
) -> str:
    """Persist one explanation row and return its trace id."""
    ensure_trace_schema()
    tid = str(trace_id or uuid4())
    created = _now_iso(now)
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO market_reaction_traces("
            "trace_id, created_at, role, agent_id, account_id, trigger_type, "
            "trigger_event_id, card_id, variant_id, guidance_id, noticed, outcome, "
            "received_json, materials_json, judgment_json, orders_json, fills_json, "
            "failures_json, extra_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tid,
                created,
                str(role),
                agent_id,
                account_id,
                str(trigger_type or ""),
                str(trigger_event_id or ""),
                str(card_id or ""),
                str(variant_id or ""),
                str(guidance_id or ""),
                1 if noticed else 0,
                str(outcome or ""),
                _json_dump(received or {}),
                _json_dump(materials or []),
                _json_dump(judgment or {}),
                _json_dump(orders or []),
                _json_dump(fills or []),
                _json_dump(failures or []),
                _json_dump(extra or {}),
            ),
        )
    return tid


def _row_to_trace(row: Any) -> Dict[str, Any]:
    data = dict(row)
    return {
        "trace_id": data.get("trace_id"),
        "created_at": data.get("created_at"),
        "role": data.get("role"),
        "agent_id": data.get("agent_id"),
        "account_id": data.get("account_id"),
        "trigger_type": data.get("trigger_type"),
        "trigger_event_id": data.get("trigger_event_id"),
        "card_id": data.get("card_id"),
        "variant_id": data.get("variant_id"),
        "guidance_id": data.get("guidance_id"),
        "noticed": bool(data.get("noticed")),
        "outcome": data.get("outcome"),
        "received": _json_load(data.get("received_json"), {}),
        "materials": _json_load(data.get("materials_json"), []),
        "judgment": _json_load(data.get("judgment_json"), {}),
        "orders": _json_load(data.get("orders_json"), []),
        "fills": _json_load(data.get("fills_json"), []),
        "failures": _json_load(data.get("failures_json"), []),
        "extra": _json_load(data.get("extra_json"), {}),
    }


def get_trace(trace_id: str) -> Optional[Dict[str, Any]]:
    try:
        ensure_trace_schema(readonly=True)
    except SchemaNotInitializedError:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            f"SELECT * FROM {TRACE_TABLE} WHERE trace_id = ?", (str(trace_id),)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return _row_to_trace(row) if row is not None else None


def list_traces(
    *,
    account_id: Optional[str] = None,
    role: Optional[str] = None,
    variant_id: Optional[str] = None,
    card_id: Optional[str] = None,
    guidance_id: Optional[str] = None,
    noticed: Optional[bool] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    try:
        ensure_trace_schema(readonly=True)
    except SchemaNotInitializedError:
        return []
    conn = get_connection()
    clauses: List[str] = []
    params: List[Any] = []
    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(str(account_id))
    if role is not None:
        clauses.append("role = ?")
        params.append(str(role))
    if variant_id is not None:
        clauses.append("variant_id = ?")
        params.append(str(variant_id))
    if card_id is not None:
        clauses.append("card_id = ?")
        params.append(str(card_id))
    if guidance_id is not None:
        clauses.append("guidance_id = ?")
        params.append(str(guidance_id))
    if noticed is not None:
        clauses.append("noticed = ?")
        params.append(1 if noticed else 0)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    lim = max(1, min(int(limit or 50), 500))
    try:
        rows = conn.execute(
            f"SELECT * FROM {TRACE_TABLE}{where} ORDER BY created_at ASC, rowid ASC LIMIT ?",
            (*params, lim),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [_row_to_trace(row) for row in rows]


def latest_trace(**filters: Any) -> Optional[Dict[str, Any]]:
    rows = list_traces(limit=filters.pop("limit", 200), **filters)
    return rows[-1] if rows else None


__all__ = [
    "ROLE_MARKET_MAKER",
    "ROLE_TRADER",
    "TRACE_TABLE",
    "ensure_trace_schema",
    "init_market_reaction_trace_schema",
    "get_trace",
    "latest_trace",
    "list_traces",
    "record_trace",
]
