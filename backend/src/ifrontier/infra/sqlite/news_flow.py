"""SQLite persistence for M2-A viral propagation (设计 25 §2/§4, 27 §3.3).

Content lineage stays in ``news`` (``parent_variant_id``); this module stores the
*separate* propagation record:

* ``news_forward_edges`` — who forwarded which exact version to whom, through
  which channel (``MANUAL``/``NATURAL``/``PROMOTION``), which prior receipt
  (``via_delivery_id``) and edge (``parent_edge_id``), hop depth, the source
  root's immutable natural window, sent/planned/actual delivery times, and the
  resulting delivery/receipt.  An edge is one path; the same person can receive
  the same version through several paths and still gets one first receipt.
* ``news_natural_opportunities`` — at most one natural-forward decision per
  ``(recipient, variant_id)``.  It is bound to the source root's published time
  and stores the sampled decision delay, probability roll, targets and outcome.
* ``news_receipt_ledger`` — first effective receipt per ``(user, variant)``
  (room-clock), mention count for repeated arrivals, and the natural
  opportunity link.  Reaction/propagation consumers can read
  ``first_effective_receipt`` instead of re-deriving it from delivery rows.
* ``news_flow_seen_deliveries`` — incremental idempotent import cursor for
  ``news_deliveries`` rows created by existing/new delivery paths.
* ``news_flow_meta`` — per-room flow seed (and future flow flags).

The tables are additive and per-room; callers ensure them via
``ensure_schema`` (Lead's ``RoomEngine.initialize_db`` may also call
``init_news_flow_schema``).  This module performs no permission checks, no
content reads and no player-facing projections.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.schema_guard import (
    ReadyCache,
    SchemaNotInitializedError,
    execute_ddl_atomic,
    in_transaction,
    missing_objects,
)

FORWARD_EDGE_STATUSES = (
    "PENDING",
    "DELIVERED",
    "BLOCKED",
    "CANCELLED",
    "EXPIRED",
    "FAILED",
)
FORWARD_CHANNELS = ("MANUAL", "NATURAL", "PROMOTION")
NATURAL_OPPORTUNITY_STATUSES = (
    "PENDING",
    "SENT",
    "SKIPPED",
    "BLOCKED",
    "EXPIRED",
    "CANCELLED",
)

TABLES: tuple[str, ...] = (
    "news_forward_edges",
    "news_natural_opportunities",
    "news_receipt_ledger",
    "news_flow_seen_deliveries",
    "news_flow_meta",
)

INDEXES: tuple[str, ...] = (
    "idx_news_forward_edge_variant_to",
    "idx_news_forward_edge_from_status",
    "idx_news_forward_edge_to_status",
    "idx_news_forward_edge_via_delivery",
    "idx_news_forward_edge_delivery",
    "idx_news_forward_edge_parent",
    "idx_news_forward_edge_request_key",
    "idx_news_forward_edge_source_group",
    "idx_news_natural_opp_variant_user",
    "idx_news_natural_opp_status_due",
    "idx_news_natural_opp_source_group",
    "idx_news_receipt_user_variant",
    "idx_news_receipt_source_group",
    "idx_news_receipt_first_time",
    "idx_news_receipt_user_read",
    "idx_news_receipt_user_unread_order",
)

_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS news_forward_edges (
        edge_id TEXT PRIMARY KEY,
        variant_id TEXT NOT NULL,
        root_variant_id TEXT NOT NULL,
        source_group TEXT NOT NULL,
        from_user TEXT NOT NULL,
        via_delivery_id TEXT,
        parent_edge_id TEXT,
        to_user TEXT NOT NULL,
        channel TEXT NOT NULL,
        depth INTEGER NOT NULL DEFAULT 1,
        root_published_at TEXT NOT NULL,
        natural_window_end TEXT NOT NULL,
        sent_at TEXT NOT NULL,
        planned_delivered_at TEXT,
        delivered_at TEXT,
        decision_at TEXT,
        decision_delay_seconds INTEGER,
        transfer_delay_seconds INTEGER NOT NULL DEFAULT 0,
        delivery_id TEXT,
        visibility_level TEXT,
        delivery_reason TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        suppress_json TEXT,
        seed TEXT,
        request_key TEXT,
        correlation_id TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_natural_opportunities (
        opportunity_id TEXT PRIMARY KEY,
        dedupe_key TEXT NOT NULL UNIQUE,
        variant_id TEXT NOT NULL,
        root_variant_id TEXT NOT NULL,
        source_group TEXT NOT NULL,
        to_user TEXT NOT NULL,
        first_delivery_id TEXT,
        first_delivered_at TEXT NOT NULL,
        root_published_at TEXT NOT NULL,
        natural_window_end TEXT NOT NULL,
        decision_due_at TEXT NOT NULL,
        decision_at TEXT,
        decision_delay_seconds INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'PENDING',
        seed TEXT NOT NULL,
        roll REAL,
        willing INTEGER,
        targets_json TEXT,
        target_count INTEGER NOT NULL DEFAULT 0,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        reason TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_receipt_ledger (
        user_id TEXT NOT NULL,
        variant_id TEXT NOT NULL,
        root_variant_id TEXT NOT NULL,
        source_group TEXT NOT NULL,
        first_delivery_id TEXT,
        first_delivered_at TEXT NOT NULL,
        first_channel TEXT,
        first_from_actor TEXT,
        mention_count INTEGER NOT NULL DEFAULT 1,
        last_mentioned_at TEXT,
        last_delivery_id TEXT,
        first_edge_id TEXT,
        natural_opportunity_id TEXT,
        natural_opportunity_status TEXT,
        first_exposure_kind TEXT,
        first_exposure_at TEXT,
        first_read_at TEXT,
        first_judged_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, variant_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_flow_seen_deliveries (
        delivery_id TEXT PRIMARY KEY,
        variant_id TEXT NOT NULL,
        to_user TEXT NOT NULL,
        delivered_at TEXT NOT NULL,
        seen_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_flow_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_variant_to "
    "ON news_forward_edges(variant_id, to_user)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_from_status "
    "ON news_forward_edges(from_user, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_to_status "
    "ON news_forward_edges(to_user, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_via_delivery "
    "ON news_forward_edges(via_delivery_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_delivery "
    "ON news_forward_edges(delivery_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_parent "
    "ON news_forward_edges(parent_edge_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_request_key "
    "ON news_forward_edges(from_user, request_key)",
    "CREATE INDEX IF NOT EXISTS idx_news_forward_edge_source_group "
    "ON news_forward_edges(source_group, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_natural_opp_variant_user "
    "ON news_natural_opportunities(variant_id, to_user)",
    "CREATE INDEX IF NOT EXISTS idx_news_natural_opp_status_due "
    "ON news_natural_opportunities(status, decision_due_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_natural_opp_source_group "
    "ON news_natural_opportunities(source_group, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_receipt_user_variant "
    "ON news_receipt_ledger(user_id, variant_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_receipt_source_group "
    "ON news_receipt_ledger(source_group, first_delivered_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_receipt_first_time "
    "ON news_receipt_ledger(first_delivered_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_receipt_user_read "
    "ON news_receipt_ledger(user_id, first_read_at)",
    # Design 28 / M6: the bounded reading-cycle query filters by unread and
    # orders by (first_delivered_at, variant_id).  Covering the order columns in
    # the index removes the TEMP B-TREE sort and lets SQLite stop after LIMIT
    # rows even with 10k unread receipts for one account.
    "CREATE INDEX IF NOT EXISTS idx_news_receipt_user_unread_order "
    "ON news_receipt_ledger(user_id, first_read_at, first_delivered_at, variant_id)",
)

_RECEIPT_ATTENTION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("first_exposure_kind", "TEXT"),
    ("first_exposure_at", "TEXT"),
    ("first_read_at", "TEXT"),
    ("first_judged_at", "TEXT"),
)

_READY = ReadyCache()


# ---------------------------------------------------------------------------
# Schema bootstrap / readiness
# ---------------------------------------------------------------------------


def schema_status(conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Read-only readiness probe (diagnostics / old-room checks)."""
    conn = conn if conn is not None else get_connection()
    missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    return {
        "schema_ready": not missing_tables and not missing_indexes,
        "tables": list(TABLES),
        "missing_tables": missing_tables,
        "missing_indexes": missing_indexes,
    }


def init_news_flow_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """Create the additive tables/indexes atomically (room bootstrap/migration)."""
    conn = conn if conn is not None else get_connection()
    execute_ddl_atomic(conn, _TABLE_STATEMENTS)
    _ensure_receipt_attention_columns(conn)
    execute_ddl_atomic(conn, _INDEX_STATEMENTS)
    if not in_transaction(conn):
        _READY.add(conn)


def ensure_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """Ensure flow tables exist; lazily create outside any active transaction.

    Inside a caller transaction the helper refuses to create missing tables
    (raises ``SchemaNotInitializedError``) rather than committing the caller's
    work; callers ensure schema before opening their business transaction.
    """
    conn = conn if conn is not None else get_connection()
    if _READY.contains(conn):
        return
    missing_tables, _ = missing_objects(conn, TABLES, INDEXES)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "news_flow",
                missing_tables,
                in_transaction=True,
                migration="init_news_flow_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
    missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    _ensure_receipt_attention_columns(conn)
    if missing_indexes:
        execute_ddl_atomic(conn, _INDEX_STATEMENTS)
        missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    else:
        # New index on the migrated receipt table (a room upgraded from the
        # previous round may have all old indexes already).
        execute_ddl_atomic(conn, _INDEX_STATEMENTS)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY.add(conn)


def _ensure_receipt_attention_columns(conn: sqlite3.Connection) -> None:
    """Additive migration for reading/exposure/judgment markers on old rooms."""
    try:
        rows = conn.execute("PRAGMA table_info(news_receipt_ledger)").fetchall()
    except sqlite3.OperationalError:
        return
    existing = {str(row[1]) for row in rows}
    if not existing:
        return
    for column, type_def in _RECEIPT_ATTENTION_COLUMNS:
        if column in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE news_receipt_ledger ADD COLUMN {column} {type_def}")
        except sqlite3.OperationalError:
            # A concurrent/read-only caller may race the migration; read paths
            # tolerate a still-old table (optional columns read as None).
            continue
    try:
        conn.commit()
    except sqlite3.OperationalError:
        pass


# ---------------------------------------------------------------------------
# Small row/JSON helpers
# ---------------------------------------------------------------------------


def _row_dict(row: Any) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def _rows(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


def json_load(raw: Any, default: Any = None) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if raw is None or raw == "":
        return {} if default is None else default
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return {} if default is None else default


def _json_default(value: Any) -> Any:
    """JSON fallback for audit payloads (room-clock datetimes, UUIDs, etc.)."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def json_dump(payload: Any) -> str:
    return json.dumps(
        payload if payload is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        default=_json_default,
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _filters(
    clauses: Sequence[str],
    params: Sequence[Any],
    *,
    column: str,
    value: Any,
    op: str = "=",
) -> None:
    if value is None:
        return
    if isinstance(value, (list, tuple, set)):
        values = [str(v) for v in value if v is not None]
        if not values:
            return
        marks = ",".join("?" for _ in values)
        clauses.append(f"{column} IN ({marks})")
        params.extend(values)
        return
    clauses.append(f"{column} {op} ?")
    params.append(str(value))


# ---------------------------------------------------------------------------
# Forward edges
# ---------------------------------------------------------------------------


_EDGE_COLUMNS = (
    "edge_id",
    "variant_id",
    "root_variant_id",
    "source_group",
    "from_user",
    "via_delivery_id",
    "parent_edge_id",
    "to_user",
    "channel",
    "depth",
    "root_published_at",
    "natural_window_end",
    "sent_at",
    "planned_delivered_at",
    "delivered_at",
    "decision_at",
    "decision_delay_seconds",
    "transfer_delay_seconds",
    "delivery_id",
    "visibility_level",
    "delivery_reason",
    "status",
    "suppress_json",
    "seed",
    "request_key",
    "correlation_id",
    "error",
    "created_at",
    "updated_at",
)
_EDGE_JSON_COLUMNS = frozenset({"suppress_json"})


def insert_edge(row: Mapping[str, Any]) -> Dict[str, Any]:
    data = {key: row.get(key) for key in _EDGE_COLUMNS}
    for key in _EDGE_JSON_COLUMNS:
        if data.get(key) is not None and not isinstance(data[key], str):
            data[key] = json_dump(data[key])
    data["status"] = str(data.get("status") or "PENDING").upper()
    data["channel"] = str(data.get("channel") or "MANUAL").upper()
    data["depth"] = int(data.get("depth") or 1)
    data["transfer_delay_seconds"] = int(data.get("transfer_delay_seconds") or 0)
    now = _now_iso()
    data["created_at"] = str(data.get("created_at") or now)
    data["updated_at"] = str(data.get("updated_at") or data["created_at"])
    columns = ", ".join(_EDGE_COLUMNS)
    marks = ", ".join("?" for _ in _EDGE_COLUMNS)
    conn = get_connection()
    with conn:
        conn.execute(
            f"INSERT INTO news_forward_edges ({columns}) VALUES ({marks})",
            tuple(data[key] for key in _EDGE_COLUMNS),
        )
    return data


def get_edge(edge_id: str) -> Optional[Dict[str, Any]]:
    row = get_connection().execute(
        "SELECT * FROM news_forward_edges WHERE edge_id = ? LIMIT 1", (str(edge_id),)
    ).fetchone()
    return _row_dict(row)


def list_edges(
    *,
    variant_id: str | None = None,
    root_variant_id: str | None = None,
    source_group: str | None = None,
    to_user: str | None = None,
    from_user: str | None = None,
    status: str | Sequence[str] | None = None,
    channel: str | Sequence[str] | None = None,
    via_delivery_id: str | None = None,
    delivery_id: str | None = None,
    parent_edge_id: str | None = None,
    request_key: str | None = None,
    limit: int = 1000,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    _filters(clauses, params, column="variant_id", value=variant_id)
    _filters(clauses, params, column="root_variant_id", value=root_variant_id)
    _filters(clauses, params, column="source_group", value=source_group)
    _filters(clauses, params, column="to_user", value=to_user)
    _filters(clauses, params, column="from_user", value=from_user)
    _filters(clauses, params, column="status", value=status)
    _filters(clauses, params, column="channel", value=channel)
    _filters(clauses, params, column="via_delivery_id", value=via_delivery_id)
    _filters(clauses, params, column="delivery_id", value=delivery_id)
    _filters(clauses, params, column="parent_edge_id", value=parent_edge_id)
    _filters(clauses, params, column="request_key", value=request_key)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_connection().execute(
        f"SELECT * FROM news_forward_edges{where} "
        f"ORDER BY created_at ASC, rowid ASC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return _rows(rows)


def update_edge(edge_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {key for key in _EDGE_COLUMNS if key not in {"edge_id", "created_at"}}
    updates: Dict[str, Any] = {}
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key in _EDGE_JSON_COLUMNS and value is not None and not isinstance(value, str):
            value = json_dump(value)
        updates[key] = value
    if not updates:
        return get_edge(edge_id)
    updates["updated_at"] = _now_iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    conn = get_connection()
    with conn:
        conn.execute(
            f"UPDATE news_forward_edges SET {assignments} WHERE edge_id = ?",
            (*updates.values(), str(edge_id)),
        )
    return get_edge(edge_id)


def count_edges_for_variant(
    variant_id: str,
    *,
    channel: str | Sequence[str] | None = None,
    status: str | Sequence[str] | None = None,
) -> int:
    clauses: List[str] = ["variant_id = ?"]
    params: List[Any] = [str(variant_id)]
    _filters(clauses, params, column="channel", value=channel)
    _filters(clauses, params, column="status", value=status)
    row = get_connection().execute(
        f"SELECT COUNT(*) FROM news_forward_edges WHERE {' AND '.join(clauses)}",
        tuple(params),
    ).fetchone()
    return int(row[0]) if row is not None else 0


def find_edges_by_request_key(
    *, from_user: str, request_key: str, channel: str | None = None
) -> List[Dict[str, Any]]:
    return list_edges(
        from_user=str(from_user),
        request_key=str(request_key),
        channel=channel,
        limit=1000,
    )


# ---------------------------------------------------------------------------
# Natural opportunities
# ---------------------------------------------------------------------------


_OPPORTUNITY_COLUMNS = (
    "opportunity_id",
    "dedupe_key",
    "variant_id",
    "root_variant_id",
    "source_group",
    "to_user",
    "first_delivery_id",
    "first_delivered_at",
    "root_published_at",
    "natural_window_end",
    "decision_due_at",
    "decision_at",
    "decision_delay_seconds",
    "status",
    "seed",
    "roll",
    "willing",
    "targets_json",
    "target_count",
    "attempt_count",
    "reason",
    "created_at",
    "updated_at",
)
_OPPORTUNITY_JSON_COLUMNS = frozenset({"targets_json"})


def insert_opportunity(row: Mapping[str, Any]) -> Dict[str, Any]:
    data = {key: row.get(key) for key in _OPPORTUNITY_COLUMNS}
    for key in _OPPORTUNITY_JSON_COLUMNS:
        if data.get(key) is not None and not isinstance(data[key], str):
            data[key] = json_dump(data[key])
    data["status"] = str(data.get("status") or "PENDING").upper()
    data["decision_delay_seconds"] = int(data.get("decision_delay_seconds") or 0)
    data["target_count"] = int(data.get("target_count") or 0)
    data["attempt_count"] = int(data.get("attempt_count") or 0)
    now = _now_iso()
    data["created_at"] = str(data.get("created_at") or now)
    data["updated_at"] = str(data.get("updated_at") or data["created_at"])
    columns = ", ".join(_OPPORTUNITY_COLUMNS)
    marks = ", ".join("?" for _ in _OPPORTUNITY_COLUMNS)
    conn = get_connection()
    with conn:
        conn.execute(
            f"INSERT INTO news_natural_opportunities ({columns}) VALUES ({marks})",
            tuple(data[key] for key in _OPPORTUNITY_COLUMNS),
        )
    return data


def get_opportunity(opportunity_id: str) -> Optional[Dict[str, Any]]:
    row = get_connection().execute(
        "SELECT * FROM news_natural_opportunities WHERE opportunity_id = ? LIMIT 1",
        (str(opportunity_id),),
    ).fetchone()
    return _row_dict(row)


def get_opportunity_by_dedupe(dedupe_key: str) -> Optional[Dict[str, Any]]:
    row = get_connection().execute(
        "SELECT * FROM news_natural_opportunities WHERE dedupe_key = ? LIMIT 1",
        (str(dedupe_key),),
    ).fetchone()
    return _row_dict(row)


def get_opportunity_for(to_user: str, variant_id: str) -> Optional[Dict[str, Any]]:
    row = get_connection().execute(
        "SELECT * FROM news_natural_opportunities WHERE to_user = ? AND variant_id = ? "
        "ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (str(to_user), str(variant_id)),
    ).fetchone()
    return _row_dict(row)


def list_opportunities(
    *,
    variant_id: str | None = None,
    root_variant_id: str | None = None,
    source_group: str | None = None,
    to_user: str | None = None,
    status: str | Sequence[str] | None = None,
    limit: int = 1000,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    _filters(clauses, params, column="variant_id", value=variant_id)
    _filters(clauses, params, column="root_variant_id", value=root_variant_id)
    _filters(clauses, params, column="source_group", value=source_group)
    _filters(clauses, params, column="to_user", value=to_user)
    _filters(clauses, params, column="status", value=status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_connection().execute(
        f"SELECT * FROM news_natural_opportunities{where} "
        f"ORDER BY decision_due_at ASC, rowid ASC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return _rows(rows)


def list_due_opportunities(now_dt: datetime | str, *, limit: int = 500) -> List[Dict[str, Any]]:
    from ifrontier.services.game_time import parse_time_utc

    now_iso = parse_time_utc(now_dt, name="now").isoformat()
    rows = get_connection().execute(
        "SELECT * FROM news_natural_opportunities "
        "WHERE status = 'PENDING' AND decision_due_at <= ? "
        "ORDER BY decision_due_at ASC, rowid ASC LIMIT ?",
        (now_iso, max(1, int(limit))),
    ).fetchall()
    return _rows(rows)


def update_opportunity(opportunity_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = {key for key in _OPPORTUNITY_COLUMNS if key not in {"opportunity_id", "created_at"}}
    updates: Dict[str, Any] = {}
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key in _OPPORTUNITY_JSON_COLUMNS and value is not None and not isinstance(value, str):
            value = json_dump(value)
        updates[key] = value
    if not updates:
        return get_opportunity(opportunity_id)
    updates["updated_at"] = _now_iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    conn = get_connection()
    with conn:
        conn.execute(
            f"UPDATE news_natural_opportunities SET {assignments} WHERE opportunity_id = ?",
            (*updates.values(), str(opportunity_id)),
        )
    return get_opportunity(opportunity_id)


def count_opportunities(
    *,
    variant_id: str | None = None,
    status: str | Sequence[str] | None = None,
    to_user: str | None = None,
) -> int:
    clauses: List[str] = []
    params: List[Any] = []
    _filters(clauses, params, column="variant_id", value=variant_id)
    _filters(clauses, params, column="status", value=status)
    _filters(clauses, params, column="to_user", value=to_user)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    row = get_connection().execute(
        f"SELECT COUNT(*) FROM news_natural_opportunities{where}", tuple(params)
    ).fetchone()
    return int(row[0]) if row is not None else 0


# ---------------------------------------------------------------------------
# First-receipt ledger
# ---------------------------------------------------------------------------


_RECEIPT_COLUMNS = (
    "user_id",
    "variant_id",
    "root_variant_id",
    "source_group",
    "first_delivery_id",
    "first_delivered_at",
    "first_channel",
    "first_from_actor",
    "mention_count",
    "last_mentioned_at",
    "last_delivery_id",
    "first_edge_id",
    "natural_opportunity_id",
    "natural_opportunity_status",
    "created_at",
    "updated_at",
)


def get_receipt(user_id: str, variant_id: str) -> Optional[Dict[str, Any]]:
    row = get_connection().execute(
        "SELECT * FROM news_receipt_ledger WHERE user_id = ? AND variant_id = ? LIMIT 1",
        (str(user_id), str(variant_id)),
    ).fetchone()
    return _row_dict(row)


def upsert_receipt(row: Mapping[str, Any]) -> Dict[str, Any]:
    data = {key: row.get(key) for key in _RECEIPT_COLUMNS}
    data["mention_count"] = max(1, int(data.get("mention_count") or 1))
    now = _now_iso()
    data["created_at"] = str(data.get("created_at") or now)
    data["updated_at"] = str(data.get("updated_at") or now)
    columns = ", ".join(_RECEIPT_COLUMNS)
    marks = ", ".join("?" for _ in _RECEIPT_COLUMNS)
    updates = ", ".join(
        f"{key} = excluded.{key}"
        for key in _RECEIPT_COLUMNS
        if key not in {"user_id", "variant_id", "created_at"}
    )
    conn = get_connection()
    with conn:
        conn.execute(
            f"INSERT INTO news_receipt_ledger ({columns}) VALUES ({marks}) "
            f"ON CONFLICT(user_id, variant_id) DO UPDATE SET {updates}",
            tuple(data[key] for key in _RECEIPT_COLUMNS),
        )
    return get_receipt(str(data["user_id"]), str(data["variant_id"])) or data


def update_receipt(user_id: str, variant_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = (
        set(_RECEIPT_COLUMNS)
        | {column for column, _type in _RECEIPT_ATTENTION_COLUMNS}
    ) - {"user_id", "variant_id", "created_at"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        return get_receipt(user_id, variant_id)
    updates["updated_at"] = _now_iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    conn = get_connection()
    with conn:
        conn.execute(
            f"UPDATE news_receipt_ledger SET {assignments} WHERE user_id = ? AND variant_id = ?",
            (*updates.values(), str(user_id), str(variant_id)),
        )
    return get_receipt(user_id, variant_id)


_WEAK_EXPOSURE_KINDS = frozenset({"", "STRANGER_PRIVATE", "UNKNOWN"})


def mark_exposure(
    user_id: str,
    variant_id: str,
    *,
    kind: str,
    at: str,
    overwrite_weak: bool = True,
) -> Optional[Dict[str, Any]]:
    """Record first/effective exposure kind on the existing receipt ledger row.

    A weak receipt (stranger private submission/unknown) is upgraded when a
    later paid/subscribed/natural/system exposure actually happens, so a paid
    promotion is not swallowed by an earlier unread inbox row.
    """
    receipt = get_receipt(user_id, variant_id)
    if receipt is None:
        return None
    current = str(receipt.get("first_exposure_kind") or "")
    new_kind = str(kind or "").strip()
    should_write = bool(new_kind) and (
        not current
        or (
            overwrite_weak
            and current in _WEAK_EXPOSURE_KINDS
            and new_kind not in _WEAK_EXPOSURE_KINDS
        )
    )
    if not should_write:
        return receipt
    return update_receipt(
        user_id,
        variant_id,
        first_exposure_kind=new_kind,
        first_exposure_at=str(at),
    )


def mark_read(user_id: str, variant_id: str, at: str) -> bool:
    """Mark first read (attention cycle or direct judgment) once; idempotent."""
    receipt = get_receipt(user_id, variant_id)
    if receipt is None:
        return False
    if str(receipt.get("first_read_at") or ""):
        return False
    update_receipt(user_id, variant_id, first_read_at=str(at))
    return True


def mark_judged(user_id: str, variant_id: str, at: str) -> bool:
    """Mark first judgment once; idempotent.  Paid repeats after this do not
    schedule another urgent reaction for the same exact version."""
    receipt = get_receipt(user_id, variant_id)
    if receipt is None:
        return False
    if str(receipt.get("first_judged_at") or ""):
        return False
    update_receipt(user_id, variant_id, first_judged_at=str(at))
    return True


def is_judged(user_id: str, variant_id: str) -> bool:
    receipt = get_receipt(user_id, variant_id)
    return bool(receipt and str(receipt.get("first_judged_at") or ""))


def is_read(user_id: str, variant_id: str) -> bool:
    receipt = get_receipt(user_id, variant_id)
    return bool(receipt and str(receipt.get("first_read_at") or ""))


def list_receipts(
    *,
    user_id: str | None = None,
    variant_id: str | None = None,
    root_variant_id: str | None = None,
    source_group: str | None = None,
    limit: int = 1000,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    _filters(clauses, params, column="user_id", value=user_id)
    _filters(clauses, params, column="variant_id", value=variant_id)
    _filters(clauses, params, column="root_variant_id", value=root_variant_id)
    _filters(clauses, params, column="source_group", value=source_group)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = get_connection().execute(
        f"SELECT * FROM news_receipt_ledger{where} "
        f"ORDER BY first_delivered_at ASC, rowid ASC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return _rows(rows)


def count_receipts(
    *,
    variant_id: str | None = None,
    root_variant_id: str | None = None,
    source_group: str | None = None,
) -> int:
    clauses: List[str] = []
    params: List[Any] = []
    _filters(clauses, params, column="variant_id", value=variant_id)
    _filters(clauses, params, column="root_variant_id", value=root_variant_id)
    _filters(clauses, params, column="source_group", value=source_group)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    row = get_connection().execute(
        f"SELECT COUNT(*) FROM news_receipt_ledger{where}", tuple(params)
    ).fetchone()
    return int(row[0]) if row is not None else 0


# ---------------------------------------------------------------------------
# Seen-delivery cursor
# ---------------------------------------------------------------------------


def is_delivery_seen(delivery_id: str) -> bool:
    row = get_connection().execute(
        "SELECT 1 FROM news_flow_seen_deliveries WHERE delivery_id = ? LIMIT 1",
        (str(delivery_id),),
    ).fetchone()
    return row is not None


def mark_delivery_seen(
    *,
    delivery_id: str,
    variant_id: str,
    to_user: str,
    delivered_at: str,
    seen_at: str,
) -> bool:
    """Record one delivery id as imported; returns True only for the first call."""
    conn = get_connection()
    with conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO news_flow_seen_deliveries "
            "(delivery_id, variant_id, to_user, delivered_at, seen_at) VALUES (?, ?, ?, ?, ?)",
            (str(delivery_id), str(variant_id), str(to_user), str(delivered_at), str(seen_at)),
        )
    return int(cursor.rowcount or 0) > 0


def unseen_deliveries(*, limit: int = 500) -> List[Dict[str, Any]]:
    """Legacy ``news_deliveries`` rows not yet imported (room-clock ordered)."""
    rows = get_connection().execute(
        "SELECT d.rowid AS _rowid, d.delivery_id, d.card_id, d.variant_id, "
        "d.to_player_id, d.from_actor_id, d.visibility_level, d.delivery_reason, "
        "d.delivered_at "
        "FROM news_deliveries d "
        "LEFT JOIN news_flow_seen_deliveries s ON s.delivery_id = d.delivery_id "
        "WHERE s.delivery_id IS NULL "
        "ORDER BY d.delivered_at ASC, d.rowid ASC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    return _rows(rows)


def count_unseen_deliveries() -> int:
    row = get_connection().execute(
        "SELECT COUNT(*) FROM news_deliveries d "
        "LEFT JOIN news_flow_seen_deliveries s ON s.delivery_id = d.delivery_id "
        "WHERE s.delivery_id IS NULL"
    ).fetchone()
    return int(row[0]) if row is not None else 0


# ---------------------------------------------------------------------------
# Meta (room flow seed / immutable material fallback times)
# ---------------------------------------------------------------------------


def get_meta(key: str) -> Optional[str]:
    row = get_connection().execute(
        "SELECT value FROM news_flow_meta WHERE key = ? LIMIT 1", (str(key),)
    ).fetchone()
    return str(row["value"]) if row is not None else None


def set_meta_if_absent(key: str, value: str) -> str:
    existing = get_meta(key)
    if existing is not None:
        return existing
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO news_flow_meta (key, value, updated_at) VALUES (?, ?, ?)",
            (str(key), str(value), _now_iso()),
        )
    stored = get_meta(key)
    return stored if stored is not None else str(value)


def set_meta(key: str, value: str) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO news_flow_meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(key), str(value), _now_iso()),
        )


__all__ = [
    "FORWARD_EDGE_STATUSES",
    "FORWARD_CHANNELS",
    "NATURAL_OPPORTUNITY_STATUSES",
    "TABLES",
    "INDEXES",
    "schema_status",
    "init_news_flow_schema",
    "ensure_schema",
    "json_load",
    "json_dump",
    "insert_edge",
    "get_edge",
    "list_edges",
    "update_edge",
    "count_edges_for_variant",
    "find_edges_by_request_key",
    "insert_opportunity",
    "get_opportunity",
    "get_opportunity_by_dedupe",
    "get_opportunity_for",
    "list_opportunities",
    "list_due_opportunities",
    "update_opportunity",
    "count_opportunities",
    "get_receipt",
    "upsert_receipt",
    "update_receipt",
    "list_receipts",
    "count_receipts",
    "is_delivery_seen",
    "mark_delivery_seen",
    "unseen_deliveries",
    "count_unseen_deliveries",
    "get_meta",
    "set_meta_if_absent",
    "set_meta",
]
