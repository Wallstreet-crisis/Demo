"""Additive persistence for the P1.4/P1.5 black market and intelligence inventory.

This module owns four additive tables in the room SQLite database:

``news_market_offers``
    Server-side quotes.  A shelf item is one concrete offering with a stable
    ``shelf_item_id``; each quote window is an immutable ``offer_id`` with a
    server price, price version, validity and remaining stock.  Repricing or
    expiry supersedes the old offer instead of mutating its price in place, so
    an old quote can never be replayed at the old price.

``news_inventory_instances``
    One concrete holding per purchase (IMMEDIATE/MANUAL/AUTO_CHAIN).  It stores
    references (card/variant/chain/offer), owner, lifecycle state and the
    rights template - never a copy of the news text or of the knowledge feed.

``news_inventory_events``
    Append-only lifecycle stubs (purchase, activation, transfer, destroy,
    consume, disclosure).  A consumed/destroyed instance keeps its row and
    events so the action leaves an auditable stub.

``news_market_receipts``
    Immutable receipts for purchase/activation/transfer/destroy/consume and
    disclosure; readable by their parties and used to verify a deal.

The tables are additive.  :func:`init_news_market_schema` is safe to call from
``schema.init_schema`` (lead integration) and the lazy
:func:`ensure_news_market_schema` refuses to create tables inside an active
caller transaction (``schema_guard`` rules), so a business rollback can never
commit half a schema.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.schema_guard import (
    ReadyCache,
    SchemaNotInitializedError,
    execute_ddl_atomic,
    in_transaction,
    missing_objects,
    schema_ready,
)

TABLES: tuple[str, ...] = (
    "news_market_offers",
    "news_inventory_instances",
    "news_inventory_events",
    "news_market_receipts",
)

OFFER_STATUSES = ("OFFERED", "SOLD_OUT", "EXPIRED", "SUPERSEDED")
INSTANCE_STATUSES = ("HELD", "ACTIVE", "CONSUMED", "DESTROYED")
INSTANCE_EVENT_TYPES = (
    "INSTANCE_CREATED",
    "ACTIVATED",
    "TRANSFERRED",
    "DESTROYED",
    "CONSUMED",
    "DISCLOSED",
)

_TABLE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS news_market_offers (
        offer_id TEXT PRIMARY KEY,
        shelf_item_id TEXT NOT NULL,
        buyer_user_id TEXT,
        audience TEXT NOT NULL DEFAULT 'USER',
        kind TEXT NOT NULL,
        blueprint_id TEXT,
        source TEXT NOT NULL DEFAULT 'blueprint',
        scenario_id TEXT,
        delivery_mode TEXT NOT NULL,
        price_cash REAL NOT NULL,
        price_version INTEGER NOT NULL DEFAULT 1,
        stock_total INTEGER NOT NULL DEFAULT 1,
        stock_remaining INTEGER NOT NULL DEFAULT 1,
        unique_instance INTEGER NOT NULL DEFAULT 1,
        valid_until TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'OFFERED',
        content_json TEXT NOT NULL DEFAULT '{}',
        rights_json TEXT NOT NULL DEFAULT '{}',
        scope_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_inventory_instances (
        instance_id TEXT PRIMARY KEY,
        card_id TEXT NOT NULL,
        variant_id TEXT,
        kind TEXT NOT NULL,
        blueprint_id TEXT,
        source TEXT NOT NULL DEFAULT 'blueprint',
        offer_id TEXT NOT NULL,
        shelf_item_id TEXT,
        purchase_id TEXT,
        receipt_id TEXT,
        chain_id TEXT,
        owner_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'HELD',
        delivery_mode TEXT NOT NULL,
        delivery_state TEXT NOT NULL DEFAULT 'PENDING',
        permissions_json TEXT NOT NULL DEFAULT '{}',
        rights_json TEXT NOT NULL DEFAULT '{}',
        credential_id TEXT,
        intervention_kind TEXT,
        origin TEXT NOT NULL DEFAULT 'PURCHASE',
        content_hash TEXT,
        acquired_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        activated_at TEXT,
        transferred_at TEXT,
        consumed_at TEXT,
        destroyed_at TEXT,
        last_receipt_id TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_inventory_events (
        event_id TEXT PRIMARY KEY,
        instance_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        actor_id TEXT,
        from_owner_id TEXT,
        to_owner_id TEXT,
        occurred_at TEXT NOT NULL,
        receipt_id TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_market_receipts (
        receipt_id TEXT PRIMARY KEY,
        receipt_type TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        subject_id TEXT,
        offer_id TEXT,
        instance_id TEXT,
        card_id TEXT,
        correlation_id TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
)

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_news_market_offers_buyer ON news_market_offers(buyer_user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_offers_audience ON news_market_offers(audience, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_offers_shelf ON news_market_offers(shelf_item_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_offers_valid ON news_market_offers(status, valid_until)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_news_market_offers_active_shelf "
    "ON news_market_offers(shelf_item_id) WHERE status = 'OFFERED'",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_owner ON news_inventory_instances(owner_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_card ON news_inventory_instances(card_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_credential ON news_inventory_instances(credential_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_offer ON news_inventory_instances(offer_id)",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_events_instance ON news_inventory_events(instance_id, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_inventory_events_actor ON news_inventory_events(actor_id, occurred_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_receipts_subject ON news_market_receipts(subject_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_receipts_instance ON news_market_receipts(instance_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_news_market_receipts_actor ON news_market_receipts(actor_id, created_at)",
)

INDEXES: tuple[str, ...] = (
    "idx_news_market_offers_buyer",
    "idx_news_market_offers_audience",
    "idx_news_market_offers_shelf",
    "idx_news_market_offers_valid",
    "idx_news_market_offers_active_shelf",
    "idx_news_inventory_owner",
    "idx_news_inventory_card",
    "idx_news_inventory_credential",
    "idx_news_inventory_offer",
    "idx_news_inventory_events_instance",
    "idx_news_inventory_events_actor",
    "idx_news_market_receipts_subject",
    "idx_news_market_receipts_instance",
    "idx_news_market_receipts_actor",
)

_READY = ReadyCache()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def schema_status(conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Read-only readiness probe for diagnostics and old-room migration."""
    conn = conn if conn is not None else get_connection()
    missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    return {
        "schema_ready": not missing_tables and not missing_indexes,
        "tables": list(TABLES),
        "missing_tables": missing_tables,
        "missing_indexes": missing_indexes,
    }


def init_news_market_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """Create the additive tables/indexes atomically (room bootstrap/migration).

    Safe to call from ``schema.init_schema`` outside a transaction.  When a
    caller transaction is active, the DDL is joined by a savepoint and follows
    the caller's commit/rollback.
    """
    conn = conn if conn is not None else get_connection()
    statements = _TABLE_STATEMENTS + _INDEX_STATEMENTS
    execute_ddl_atomic(conn, statements)
    if not in_transaction(conn):
        _READY.add(conn)


def ensure_news_market_schema(conn: Optional[sqlite3.Connection] = None) -> None:
    """Lazily create missing tables outside any active transaction.

    Inside an active transaction the helper raises
    :class:`SchemaNotInitializedError` rather than committing the caller's
    work (same contract as the other additive modules).  Route handlers call
    this before opening their idempotent business transaction.
    """
    conn = conn if conn is not None else get_connection()
    if _READY.contains(conn):
        return
    missing_tables, _missing_indexes = missing_objects(conn, TABLES, INDEXES)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "news_market",
                missing_tables,
                in_transaction=True,
                migration="init_news_market_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
    missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    if missing_indexes:
        execute_ddl_atomic(conn, _INDEX_STATEMENTS)
        missing_tables, missing_indexes = missing_objects(conn, TABLES, INDEXES)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY.add(conn)


# ---------------------------------------------------------------------------
# Offers
# ---------------------------------------------------------------------------


def _row_dict(row: Any) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def insert_offer(row: Dict[str, Any]) -> Dict[str, Any]:
    conn = get_connection()
    now = _now_iso()
    data = dict(row)
    data.setdefault("created_at", now)
    data.setdefault("updated_at", now)
    columns = (
        "offer_id",
        "shelf_item_id",
        "buyer_user_id",
        "audience",
        "kind",
        "blueprint_id",
        "source",
        "scenario_id",
        "delivery_mode",
        "price_cash",
        "price_version",
        "stock_total",
        "stock_remaining",
        "unique_instance",
        "valid_until",
        "status",
        "content_json",
        "rights_json",
        "scope_json",
        "meta_json",
        "created_at",
        "updated_at",
    )
    values = []
    for column in columns:
        value = data.get(column)
        if column in {"content_json", "rights_json", "scope_json", "meta_json"}:
            value = json.dumps(value if isinstance(value, (dict, list)) else (value or {}), ensure_ascii=False)
        elif column == "unique_instance":
            value = 1 if value else 0
        elif column in {"price_version", "stock_total", "stock_remaining"}:
            value = int(value)
        elif column == "price_cash":
            value = float(value)
        values.append(value)
    placeholders = ", ".join("?" for _ in columns)
    with conn:
        conn.execute(
            f"INSERT INTO news_market_offers ({', '.join(columns)}) VALUES ({placeholders})",
            tuple(values),
        )
    return get_offer(str(data["offer_id"])) or data


def get_offer(offer_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute("SELECT * FROM news_market_offers WHERE offer_id = ?", (str(offer_id),)).fetchone()
    return _row_dict(row)


def get_offer_by_shelf_item(shelf_item_id: str, *, status: str = "OFFERED") -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM news_market_offers WHERE shelf_item_id = ? AND status = ? ORDER BY price_version DESC, created_at DESC LIMIT 1",
        (str(shelf_item_id), str(status)),
    ).fetchone()
    return _row_dict(row)


def list_offers_for_buyer(actor: str) -> List[Dict[str, Any]]:
    """Active USER offers addressed to ``actor`` plus active PUBLIC offers."""
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM news_market_offers
        WHERE status = 'OFFERED'
          AND (audience = 'PUBLIC' OR (audience = 'USER' AND buyer_user_id = ?))
        ORDER BY created_at ASC, offer_id ASC
        """,
        (str(actor),),
    ).fetchall()
    return [dict(r) for r in rows]


def list_offers_for_actor_all(actor: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM news_market_offers
        WHERE audience = 'PUBLIC' OR (audience = 'USER' AND buyer_user_id = ?)
        ORDER BY created_at DESC, offer_id ASC
        """,
        (str(actor),),
    ).fetchall()
    return [dict(r) for r in rows]


def mark_offer_status(offer_id: str, status: str, *, updated_at: Optional[str] = None) -> bool:
    conn = get_connection()
    now = updated_at or _now_iso()
    with conn:
        cur = conn.execute(
            "UPDATE news_market_offers SET status = ?, updated_at = ? WHERE offer_id = ?",
            (str(status), now, str(offer_id)),
        )
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def expire_stale_offers(*, now_iso: str, buyer_user_id: Optional[str] = None) -> int:
    """Mark expired OFFERED quotes EXPIRED so their shelf item can be requoted."""
    conn = get_connection()
    with conn:
        if buyer_user_id is None:
            cur = conn.execute(
                "UPDATE news_market_offers SET status = 'EXPIRED', updated_at = ? "
                "WHERE status = 'OFFERED' AND valid_until <= ?",
                (now_iso, now_iso),
            )
        else:
            cur = conn.execute(
                "UPDATE news_market_offers SET status = 'EXPIRED', updated_at = ? "
                "WHERE status = 'OFFERED' AND valid_until <= ? "
                "AND (audience = 'PUBLIC' OR (audience = 'USER' AND buyer_user_id = ?))",
                (now_iso, now_iso, str(buyer_user_id)),
            )
        return int(getattr(cur, "rowcount", 0) or 0)


def supersede_active_offers(*, buyer_user_id: str, now_iso: str, audience: str = "USER") -> int:
    """Supersede the buyer's active quotes (used by explicit shelf refresh)."""
    conn = get_connection()
    with conn:
        cur = conn.execute(
            "UPDATE news_market_offers SET status = 'SUPERSEDED', updated_at = ? "
            "WHERE status = 'OFFERED' AND audience = ? AND buyer_user_id = ?",
            (now_iso, str(audience), str(buyer_user_id)),
        )
        return int(getattr(cur, "rowcount", 0) or 0)


def claim_offer_stock(*, offer_id: str, now_iso: str) -> bool:
    """Atomically decrement stock for an OFFERED quote.

    The enclosing transaction is ``BEGIN IMMEDIATE`` (or the caller's atomic
    block), so two buyers cannot both observe the last unit as available.  A
    failed claim leaves the row untouched.
    """
    conn = get_connection()
    with conn:
        cur = conn.execute(
            """
            UPDATE news_market_offers
            SET stock_remaining = stock_remaining - 1,
                status = CASE WHEN stock_remaining - 1 <= 0 THEN 'SOLD_OUT' ELSE status END,
                updated_at = ?
            WHERE offer_id = ? AND status = 'OFFERED' AND stock_remaining > 0
            """,
            (now_iso, str(offer_id)),
        )
        return int(getattr(cur, "rowcount", 0) or 0) > 0


# ---------------------------------------------------------------------------
# Inventory instances
# ---------------------------------------------------------------------------


_INSTANCE_COLUMNS = (
    "instance_id",
    "card_id",
    "variant_id",
    "kind",
    "blueprint_id",
    "source",
    "offer_id",
    "shelf_item_id",
    "purchase_id",
    "receipt_id",
    "chain_id",
    "owner_id",
    "status",
    "delivery_mode",
    "delivery_state",
    "permissions_json",
    "rights_json",
    "credential_id",
    "intervention_kind",
    "origin",
    "content_hash",
    "acquired_at",
    "updated_at",
    "activated_at",
    "transferred_at",
    "consumed_at",
    "destroyed_at",
    "last_receipt_id",
    "metadata_json",
)


def _instance_values(data: Dict[str, Any], columns: Sequence[str]) -> List[Any]:
    values: List[Any] = []
    for column in columns:
        value = data.get(column)
        if column in {"permissions_json", "rights_json", "metadata_json"}:
            value = json.dumps(value if isinstance(value, (dict, list)) else (value or {}), ensure_ascii=False)
        values.append(value)
    return values


def insert_instance(data: Dict[str, Any]) -> Dict[str, Any]:
    conn = get_connection()
    now = _now_iso()
    row = dict(data)
    row.setdefault("acquired_at", now)
    row.setdefault("updated_at", now)
    placeholders = ", ".join("?" for _ in _INSTANCE_COLUMNS)
    with conn:
        conn.execute(
            f"INSERT INTO news_inventory_instances ({', '.join(_INSTANCE_COLUMNS)}) VALUES ({placeholders})",
            tuple(_instance_values(row, _INSTANCE_COLUMNS)),
        )
    return get_instance(str(row["instance_id"])) or row


def get_instance(instance_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM news_inventory_instances WHERE instance_id = ?", (str(instance_id),)
    ).fetchone()
    return _row_dict(row)


def update_instance(instance_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
    allowed = set(_INSTANCE_COLUMNS) - {"instance_id"}
    updates: List[str] = []
    values: List[Any] = []
    for key, value in fields.items():
        if key not in allowed:
            raise ValueError(f"unsupported inventory field: {key}")
        if key in {"permissions_json", "rights_json", "metadata_json"} and not isinstance(value, str):
            value = json.dumps(value if isinstance(value, (dict, list)) else (value or {}), ensure_ascii=False)
        updates.append(f"{key} = ?")
        values.append(value)
    if not updates:
        return get_instance(instance_id)
    values.append(str(instance_id))
    conn = get_connection()
    with conn:
        conn.execute(
            f"UPDATE news_inventory_instances SET {', '.join(updates)} WHERE instance_id = ?",
            tuple(values),
        )
    return get_instance(instance_id)


def list_instances_by_owner(owner_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM news_inventory_instances WHERE owner_id = ? ORDER BY acquired_at DESC, instance_id ASC",
        (str(owner_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def list_instances_by_card(card_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM news_inventory_instances WHERE card_id = ? ORDER BY acquired_at ASC",
        (str(card_id),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Inventory events / receipts
# ---------------------------------------------------------------------------


def insert_inventory_event(
    *,
    instance_id: str,
    event_type: str,
    actor_id: Optional[str] = None,
    from_owner_id: Optional[str] = None,
    to_owner_id: Optional[str] = None,
    occurred_at: Optional[str] = None,
    receipt_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    event_id: Optional[str] = None,
) -> Dict[str, Any]:
    conn = get_connection()
    row = {
        "event_id": str(event_id or f"iev:{uuid4()}"),
        "instance_id": str(instance_id),
        "event_type": str(event_type),
        "actor_id": actor_id,
        "from_owner_id": from_owner_id,
        "to_owner_id": to_owner_id,
        "occurred_at": occurred_at or _now_iso(),
        "receipt_id": receipt_id,
        "payload_json": json.dumps(payload or {}, ensure_ascii=False),
    }
    with conn:
        conn.execute(
            """
            INSERT INTO news_inventory_events(
                event_id, instance_id, event_type, actor_id, from_owner_id,
                to_owner_id, occurred_at, receipt_id, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["event_id"],
                row["instance_id"],
                row["event_type"],
                row["actor_id"],
                row["from_owner_id"],
                row["to_owner_id"],
                row["occurred_at"],
                row["receipt_id"],
                row["payload_json"],
            ),
        )
    return row


def list_inventory_events(instance_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM news_inventory_events WHERE instance_id = ? ORDER BY rowid ASC",
        (str(instance_id),),
    ).fetchall()
    return [dict(r) for r in rows]


def list_inventory_events_for_actor(actor_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM news_inventory_events
        WHERE actor_id = ? OR from_owner_id = ? OR to_owner_id = ?
        ORDER BY rowid DESC
        """,
        (str(actor_id), str(actor_id), str(actor_id)),
    ).fetchall()
    return [dict(r) for r in rows]


def insert_receipt(
    *,
    receipt_type: str,
    actor_id: str,
    payload: Dict[str, Any],
    subject_id: Optional[str] = None,
    offer_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    card_id: Optional[str] = None,
    correlation_id: Optional[str] = None,
    created_at: Optional[str] = None,
    receipt_id: Optional[str] = None,
) -> Dict[str, Any]:
    conn = get_connection()
    row = {
        "receipt_id": str(receipt_id or f"rcpt:{uuid4()}"),
        "receipt_type": str(receipt_type),
        "actor_id": str(actor_id),
        "subject_id": subject_id,
        "offer_id": offer_id,
        "instance_id": instance_id,
        "card_id": card_id,
        "correlation_id": correlation_id,
        "payload_json": json.dumps(payload or {}, ensure_ascii=False),
        "created_at": created_at or _now_iso(),
    }
    with conn:
        conn.execute(
            """
            INSERT INTO news_market_receipts(
                receipt_id, receipt_type, actor_id, subject_id, offer_id,
                instance_id, card_id, correlation_id, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["receipt_id"],
                row["receipt_type"],
                row["actor_id"],
                row["subject_id"],
                row["offer_id"],
                row["instance_id"],
                row["card_id"],
                row["correlation_id"],
                row["payload_json"],
                row["created_at"],
            ),
        )
    return row


def get_receipt(receipt_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM news_market_receipts WHERE receipt_id = ?", (str(receipt_id),)
    ).fetchone()
    return _row_dict(row)


def list_receipts_for_instance(instance_id: str) -> List[Dict[str, Any]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM news_market_receipts WHERE instance_id = ? ORDER BY created_at ASC",
        (str(instance_id),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Ledger helper for resale cash settlement
# ---------------------------------------------------------------------------


def credit_cash_account(*, account_id: str, amount: float, event_id: str, created_at: Optional[str] = None) -> None:
    """Credit the seller side of a resale in the existing ledger schema.

    The buyer's debit goes through ``ledger.spend_cash``; this helper writes the
    matching positive CASH entry and account update inside the same caller
    transaction, so the pair conserves cash and is atomic with ownership.
    """
    value = float(amount)
    if value <= 0:
        return
    account_id = str(account_id).strip().lower()
    now = created_at or _now_iso()
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash) VALUES (?, 'user', 0)",
            (account_id,),
        )
        conn.execute(
            "INSERT INTO ledger_entries(entry_id, account_id, asset_type, symbol, delta, event_id, created_at) "
            "VALUES (?, ?, 'CASH', 'CASH', ?, ?, ?)",
            (str(uuid4()), account_id, value, str(event_id), now),
        )
        conn.execute("UPDATE accounts SET cash = cash + ? WHERE account_id = ?", (value, account_id))


__all__ = [
    "INSTANCE_EVENT_TYPES",
    "INSTANCE_STATUSES",
    "OFFER_STATUSES",
    "TABLES",
    "claim_offer_stock",
    "credit_cash_account",
    "ensure_news_market_schema",
    "expire_stale_offers",
    "get_instance",
    "get_offer",
    "get_offer_by_shelf_item",
    "get_receipt",
    "init_news_market_schema",
    "insert_inventory_event",
    "insert_instance",
    "insert_offer",
    "insert_receipt",
    "list_inventory_events",
    "list_inventory_events_for_actor",
    "list_instances_by_card",
    "list_instances_by_owner",
    "list_offers_for_actor_all",
    "list_offers_for_buyer",
    "list_receipts_for_instance",
    "mark_offer_status",
    "schema_status",
    "supersede_active_offers",
    "update_instance",
]
