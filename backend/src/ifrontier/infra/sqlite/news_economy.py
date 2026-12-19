"""Isolated SQLite storage for M3 cash promotion and suppression.

Owns the ``news_economy_*`` tables (created by :func:`ensure_schema`), all
real-ledger movements for the M3 escrow accounts, and idempotent audit/query
helpers.  Money is stored in integer cents in the M3 tables; ledger moves are
double-entry CASH/CASH rows whose deltas are exactly ``cents / 100``.  The
base ``accounts``/``ledger_entries`` tables are owned by ``infra.sqlite.ledger``
and only extended here through ordinary ledger rows.

Escrow design (approved by Lead):

* player -> ``system:news_promo_escrow`` at promotion acceptance (full reserve);
* promotion escrow -> ``system:news_economy_revenue`` for each real delivery;
* blocked promo opportunity: escrow -> revenue for the disclosed channel fee
  and escrow -> player for the unused part;
* suppression buyer -> ``system:news_suppression_escrow`` at acceptance;
* suppression escrow -> revenue for each blocked opportunity (one charge per
  opportunity, exact version budget before source budget);
* unused suppression escrow -> buyer at expiry.

No function here calls an online model and no code path deletes deliveries,
trades, facts, contracts or inspection records.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection, is_transaction_active
from ifrontier.services.game_time import parse_time_utc

SYSTEM_PROMO_ESCROW = "system:news_promo_escrow"
SYSTEM_SUPPRESSION_ESCROW = "system:news_suppression_escrow"
SYSTEM_REVENUE = "system:news_economy_revenue"
SYSTEM_ACCOUNTS = (SYSTEM_PROMO_ESCROW, SYSTEM_SUPPRESSION_ESCROW, SYSTEM_REVENUE)

LEDGER_EVENT_PREFIX = "news-economy:"


class NewsEconomyError(Exception):
    """Business refusal with a stable code and a non-leaking detail."""

    def __init__(self, detail: str, *, status_code: int = 400, code: str = "ECONOMY_ERROR"):
        super().__init__(detail)
        self.detail = str(detail)
        self.status_code = int(status_code)
        self.code = str(code)

    def public(self) -> Dict[str, Any]:
        return {"code": self.code, "detail": self.detail}


def _iso(dt: datetime) -> str:
    return parse_time_utc(dt).isoformat()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news_economy_quotes (
    quote_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('PROMOTION', 'SUPPRESSION')),
    actor_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    request_key TEXT,
    result_json TEXT NOT NULL,
    pricing_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_economy_quotes_actor
    ON news_economy_quotes(actor_id, kind, created_at);

CREATE TABLE IF NOT EXISTS news_economy_requests (
    request_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS news_economy_promotions (
    promotion_id TEXT PRIMARY KEY,
    quote_id TEXT,
    actor_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    card_id TEXT NOT NULL,
    source_group TEXT NOT NULL,
    audience_mode TEXT NOT NULL,
    recipient_count INTEGER NOT NULL,
    price_per_delivery_cents INTEGER NOT NULL,
    reserved_cents INTEGER NOT NULL,
    spent_cents INTEGER NOT NULL DEFAULT 0,
    channel_fee_cents INTEGER NOT NULL DEFAULT 0,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    released_cents INTEGER NOT NULL DEFAULT 0,
    channel_fee_ratio TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'COMPLETED', 'RELEASED')),
    pricing_json TEXT NOT NULL,
    request_key TEXT,
    correlation_id TEXT,
    accepted_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_economy_promotions_actor
    ON news_economy_promotions(actor_id, accepted_at);
CREATE INDEX IF NOT EXISTS idx_news_economy_promotions_status
    ON news_economy_promotions(status, accepted_at);

CREATE TABLE IF NOT EXISTS news_economy_promotion_batches (
    promotion_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'DONE', 'RELEASED')),
    recipient_count INTEGER NOT NULL,
    sent_count INTEGER NOT NULL DEFAULT 0,
    blocked_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    delivery_cost_cents INTEGER NOT NULL DEFAULT 0,
    channel_fee_cents INTEGER NOT NULL DEFAULT 0,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    suppression_paid_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    task_id TEXT,
    result_json TEXT,
    PRIMARY KEY (promotion_id, batch_index)
);
CREATE INDEX IF NOT EXISTS idx_news_economy_batches_due
    ON news_economy_promotion_batches(status, due_at);

CREATE TABLE IF NOT EXISTS news_economy_opportunities (
    opportunity_id TEXT PRIMARY KEY,
    promotion_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,
    recipient_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    source_group TEXT NOT NULL,
    batch_cutoff_at TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'SENT', 'BLOCKED', 'FAILED')),
    price_cents INTEGER NOT NULL,
    delivery_cost_cents INTEGER NOT NULL DEFAULT 0,
    channel_fee_cents INTEGER NOT NULL DEFAULT 0,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    suppression_id TEXT,
    suppression_scope TEXT,
    suppression_paid_cents INTEGER NOT NULL DEFAULT 0,
    delivery_id TEXT,
    receipt_id TEXT,
    reason TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_economy_opportunities_batch
    ON news_economy_opportunities(promotion_id, batch_index, opportunity_id);
CREATE INDEX IF NOT EXISTS idx_news_economy_opportunities_status
    ON news_economy_opportunities(status);

CREATE TABLE IF NOT EXISTS news_economy_suppressions (
    suppression_id TEXT PRIMARY KEY,
    quote_id TEXT,
    buyer_id TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('VERSION', 'SOURCE')),
    target_variant_id TEXT,
    source_group TEXT NOT NULL,
    unit_price_cents INTEGER NOT NULL,
    reserved_cents INTEGER NOT NULL,
    spent_cents INTEGER NOT NULL DEFAULT 0,
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'RELEASED')),
    expires_at TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    released_at TEXT,
    request_key TEXT,
    correlation_id TEXT,
    pricing_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_news_economy_suppressions_match
    ON news_economy_suppressions(status, scope, target_variant_id, source_group, accepted_at);
CREATE INDEX IF NOT EXISTS idx_news_economy_suppressions_expiry
    ON news_economy_suppressions(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_news_economy_suppressions_buyer
    ON news_economy_suppressions(buyer_id, accepted_at);

CREATE TABLE IF NOT EXISTS news_economy_decisions (
    decision_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL UNIQUE,
    opportunity_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('NATURAL', 'PROMOTION')),
    allowed INTEGER NOT NULL,
    suppressed INTEGER NOT NULL,
    channel_blocked INTEGER NOT NULL,
    reason TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    source_group TEXT NOT NULL,
    actor_id TEXT,
    to_user TEXT,
    promotion_id TEXT,
    batch_index INTEGER,
    cutoff_at TEXT NOT NULL,
    price_cents INTEGER NOT NULL DEFAULT 0,
    suppression_cost_cents INTEGER NOT NULL DEFAULT 0,
    channel_fee_cents INTEGER NOT NULL DEFAULT 0,
    refund_cents INTEGER NOT NULL DEFAULT 0,
    suppression_id TEXT,
    suppression_scope TEXT,
    remaining_suppression_cents INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_news_economy_decisions_opportunity
    ON news_economy_decisions(opportunity_id, channel);
CREATE INDEX IF NOT EXISTS idx_news_economy_decisions_suppression
    ON news_economy_decisions(suppression_id, created_at);
CREATE INDEX IF NOT EXISTS idx_news_economy_decisions_promotion
    ON news_economy_decisions(promotion_id, batch_index);
"""


def _schema_statements() -> Iterable[str]:
    for raw in _SCHEMA_SQL.split(";"):
        stmt = raw.strip()
        if stmt:
            yield stmt


def ensure_schema() -> None:
    """Create M3 tables/indexes if absent (idempotent; no old table changes)."""
    conn = get_connection()
    for statement in _schema_statements():
        conn.execute(statement)
    if not is_transaction_active():
        conn.commit()


def ensure_system_accounts() -> None:
    """Ensure the three M3 system accounts exist with owner_type='system'."""
    conn = get_connection()
    for account_id in SYSTEM_ACCOUNTS:
        conn.execute(
            "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash, status, total_valuation) "
            "VALUES (?, 'system', 0, 'ACTIVE', 0)",
            (account_id,),
        )
        conn.execute(
            "UPDATE accounts SET owner_type = 'system' WHERE account_id = ? AND owner_type != 'system'",
            (account_id,),
        )
    if not is_transaction_active():
        conn.commit()


def _row(row: Any) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def _rows(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


def get_system_accounts() -> List[Dict[str, Any]]:
    conn = get_connection()
    placeholders = ",".join("?" for _ in SYSTEM_ACCOUNTS)
    return _rows(
        conn.execute(
            f"SELECT account_id, owner_type, cash, status FROM accounts WHERE account_id IN ({placeholders}) ORDER BY account_id",
            SYSTEM_ACCOUNTS,
        ).fetchall()
    )


# ---------------------------------------------------------------------------
# Double-entry cash movements
# ---------------------------------------------------------------------------


def _insert_ledger(cur: Any, account_id: str, delta: float, event_id: str, created_at: str) -> None:
    cur.execute(
        "INSERT INTO ledger_entries(entry_id, account_id, asset_type, symbol, delta, event_id, created_at) "
        "VALUES (?, ?, 'CASH', 'CASH', ?, ?, ?)",
        (str(uuid4()), account_id, float(delta), str(event_id), created_at),
    )


def move_cash_cents(
    *,
    from_account: str,
    to_account: str,
    amount_cents: int,
    event_id: str,
    created_at: Optional[str] = None,
) -> float:
    """Move an exact integer-cent amount between two accounts via the ledger.

    Raises ``ValueError("insufficient cash")`` when the source cannot cover the
    movement; the caller's active transaction is expected to roll back.  Both
    sides receive one ``ledger_entries`` CASH row with the same unique
    ``event_id``, so every M3 movement is auditable and cash-conserving.
    """
    cents = int(amount_cents)
    if cents < 0:
        raise ValueError("cash movement must be non-negative")
    if cents == 0:
        return 0.0
    from_id = str(from_account).strip().lower()
    to_id = str(to_account).strip().lower()
    if not from_id or not to_id:
        raise ValueError("account is required")
    if from_id == to_id:
        raise ValueError("cannot move cash to the same account")
    amount = cents / 100.0
    conn = get_connection()
    cur = conn.cursor()
    if from_id in SYSTEM_ACCOUNTS:
        ensure_system_accounts()
        cur = conn.cursor()
    if to_id in SYSTEM_ACCOUNTS:
        ensure_system_accounts()
        cur = conn.cursor()
    source = cur.execute("SELECT cash FROM accounts WHERE account_id = ?", (from_id,)).fetchone()
    if source is None:
        raise ValueError("insufficient cash")
    if float(source["cash"]) < amount - 1e-9:
        raise ValueError("insufficient cash")
    cur.execute(
        "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash, status, total_valuation) "
        "VALUES (?, 'player', 0, 'ACTIVE', 0)",
        (to_id,),
    )
    cur.execute("UPDATE accounts SET cash = cash - ? WHERE account_id = ?", (amount, from_id))
    cur.execute("UPDATE accounts SET cash = cash + ? WHERE account_id = ?", (amount, to_id))
    now = created_at or _utcnow()
    _insert_ledger(cur, from_id, -amount, event_id, now)
    _insert_ledger(cur, to_id, amount, event_id, now)
    after = cur.execute("SELECT cash FROM accounts WHERE account_id = ?", (from_id,)).fetchone()
    if after is None or float(after["cash"]) < -1e-9:
        raise ValueError("negative cash balance after movement")
    return amount


# ---------------------------------------------------------------------------
# Quotes and idempotent requests
# ---------------------------------------------------------------------------


def insert_quote(
    *,
    quote_id: str,
    kind: str,
    actor_id: str,
    payload_hash: str,
    request_key: Optional[str],
    result: Mapping[str, Any],
    pricing: Mapping[str, Any],
    created_at: str,
    expires_at: Optional[str],
) -> None:
    import json

    conn = get_connection()
    conn.execute(
        "INSERT INTO news_economy_quotes(quote_id, kind, actor_id, payload_hash, request_key, result_json, pricing_json, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            quote_id,
            kind,
            actor_id,
            payload_hash,
            request_key,
            json.dumps(dict(result), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(dict(pricing), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            created_at,
            expires_at,
        ),
    )


def get_quote_row(quote_id: str) -> Optional[Dict[str, Any]]:
    return _row(get_connection().execute("SELECT * FROM news_economy_quotes WHERE quote_id = ?", (str(quote_id),)).fetchone())


def mark_quote_used(quote_id: str, used_at: str) -> None:
    get_connection().execute(
        "UPDATE news_economy_quotes SET used_at = ? WHERE quote_id = ? AND used_at IS NULL",
        (str(used_at), str(quote_id)),
    )


def get_request_row(request_key: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_requests WHERE request_key = ?", (str(request_key),)
        ).fetchone()
    )


def insert_request_row(
    *,
    request_key: str,
    kind: str,
    actor_id: str,
    payload_hash: str,
    result: Mapping[str, Any],
    created_at: str,
) -> None:
    import json

    get_connection().execute(
        "INSERT INTO news_economy_requests(request_key, kind, actor_id, payload_hash, result_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(request_key),
            kind,
            actor_id,
            payload_hash,
            json.dumps(dict(result), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            created_at,
        ),
    )


# ---------------------------------------------------------------------------
# Promotions / batches / opportunities
# ---------------------------------------------------------------------------


def insert_promotion_row(row: Mapping[str, Any]) -> None:
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    get_connection().execute(
        f"INSERT INTO news_economy_promotions({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )


def insert_batch_row(row: Mapping[str, Any]) -> None:
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    get_connection().execute(
        f"INSERT INTO news_economy_promotion_batches({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )


def insert_opportunity_row(row: Mapping[str, Any]) -> None:
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    get_connection().execute(
        f"INSERT INTO news_economy_opportunities({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )


def get_promotion_row(promotion_id: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_promotions WHERE promotion_id = ?", (str(promotion_id),)
        ).fetchone()
    )


def get_batch_row(promotion_id: str, batch_index: int) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_promotion_batches WHERE promotion_id = ? AND batch_index = ?",
            (str(promotion_id), int(batch_index)),
        ).fetchone()
    )


def list_batch_rows(promotion_id: str) -> List[Dict[str, Any]]:
    return _rows(
        get_connection().execute(
            "SELECT * FROM news_economy_promotion_batches WHERE promotion_id = ? ORDER BY batch_index",
            (str(promotion_id),),
        ).fetchall()
    )


def get_opportunity_row(opportunity_id: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_opportunities WHERE opportunity_id = ?", (str(opportunity_id),)
        ).fetchone()
    )


def list_opportunity_rows(
    promotion_id: Optional[str] = None, batch_index: Optional[int] = None
) -> List[Dict[str, Any]]:
    q = "SELECT * FROM news_economy_opportunities"
    params: List[Any] = []
    clauses: List[str] = []
    if promotion_id is not None:
        clauses.append("promotion_id = ?")
        params.append(str(promotion_id))
    if batch_index is not None:
        clauses.append("batch_index = ?")
        params.append(int(batch_index))
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY batch_index, opportunity_id"
    return _rows(get_connection().execute(q, tuple(params)).fetchall())


def update_opportunity_row(opportunity_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = sorted(fields)
    sets = ", ".join(f"{c} = ?" for c in cols)
    get_connection().execute(
        f"UPDATE news_economy_opportunities SET {sets} WHERE opportunity_id = ?",
        tuple(fields[c] for c in cols) + (str(opportunity_id),),
    )


def update_batch_row(promotion_id: str, batch_index: int, **fields: Any) -> None:
    if not fields:
        return
    cols = sorted(fields)
    sets = ", ".join(f"{c} = ?" for c in cols)
    get_connection().execute(
        f"UPDATE news_economy_promotion_batches SET {sets} WHERE promotion_id = ? AND batch_index = ?",
        tuple(fields[c] for c in cols) + (str(promotion_id), int(batch_index)),
    )


def update_promotion_row(promotion_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = sorted(fields)
    sets = ", ".join(f"{c} = ?" for c in cols)
    get_connection().execute(
        f"UPDATE news_economy_promotions SET {sets} WHERE promotion_id = ?",
        tuple(fields[c] for c in cols) + (str(promotion_id),),
    )


def list_due_batch_rows(now_iso: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    q = (
        "SELECT b.* FROM news_economy_promotion_batches b "
        "JOIN news_economy_promotions p ON p.promotion_id = b.promotion_id "
        "WHERE b.status = 'PENDING' AND p.status = 'ACTIVE' AND b.due_at <= ? "
        "ORDER BY b.due_at, b.rowid"
    )
    params: List[Any] = [now_iso]
    if limit is not None:
        q += " LIMIT ?"
        params.append(int(limit))
    return _rows(get_connection().execute(q, tuple(params)).fetchall())


# ---------------------------------------------------------------------------
# Suppressions and opportunity decisions
# ---------------------------------------------------------------------------


def insert_suppression_row(row: Mapping[str, Any]) -> None:
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    get_connection().execute(
        f"INSERT INTO news_economy_suppressions({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )


def get_suppression_row(suppression_id: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_suppressions WHERE suppression_id = ?", (str(suppression_id),)
        ).fetchone()
    )


def list_suppression_rows(*, active_only: bool = False, buyer_id: Optional[str] = None) -> List[Dict[str, Any]]:
    q = "SELECT * FROM news_economy_suppressions"
    params: List[Any] = []
    clauses: List[str] = []
    if active_only:
        clauses.append("status = 'ACTIVE'")
    if buyer_id is not None:
        clauses.append("buyer_id = ?")
        params.append(str(buyer_id))
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY accepted_at, suppression_id"
    return _rows(get_connection().execute(q, tuple(params)).fetchall())


def list_due_suppression_rows(now_iso: str) -> List[Dict[str, Any]]:
    return _rows(
        get_connection().execute(
            "SELECT * FROM news_economy_suppressions WHERE status = 'ACTIVE' AND expires_at <= ? "
            "ORDER BY expires_at, suppression_id",
            (now_iso,),
        ).fetchall()
    )


def update_suppression_row(suppression_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = sorted(fields)
    sets = ", ".join(f"{c} = ?" for c in cols)
    get_connection().execute(
        f"UPDATE news_economy_suppressions SET {sets} WHERE suppression_id = ?",
        tuple(fields[c] for c in cols) + (str(suppression_id),),
    )


def get_decision_by_dedupe(dedupe_key: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_decisions WHERE dedupe_key = ?", (str(dedupe_key),)
        ).fetchone()
    )


def get_decision_by_opportunity(opportunity_id: str, channel: str) -> Optional[Dict[str, Any]]:
    return _row(
        get_connection().execute(
            "SELECT * FROM news_economy_decisions WHERE opportunity_id = ? AND channel = ?",
            (str(opportunity_id), str(channel)),
        ).fetchone()
    )


def insert_decision_row(row: Mapping[str, Any]) -> None:
    cols = list(row.keys())
    placeholders = ",".join("?" for _ in cols)
    get_connection().execute(
        f"INSERT INTO news_economy_decisions({','.join(cols)}) VALUES ({placeholders})",
        tuple(row[c] for c in cols),
    )


def list_decision_rows(
    *, suppression_id: Optional[str] = None, promotion_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    q = "SELECT * FROM news_economy_decisions"
    params: List[Any] = []
    clauses: List[str] = []
    if suppression_id is not None:
        clauses.append("suppression_id = ?")
        params.append(str(suppression_id))
    if promotion_id is not None:
        clauses.append("promotion_id = ?")
        params.append(str(promotion_id))
    if clauses:
        q += " WHERE " + " AND ".join(clauses)
    q += " ORDER BY created_at, decision_id"
    return _rows(get_connection().execute(q, tuple(params)).fetchall())


# ---------------------------------------------------------------------------
# Reconciliation / audit
# ---------------------------------------------------------------------------


def reconcile_economy() -> Dict[str, Any]:
    """Return conservation data for M3 ledger moves and system accounts."""
    conn = get_connection()
    events = _rows(
        conn.execute(
            "SELECT event_id, COUNT(*) AS entries, ROUND(SUM(delta), 6) AS net "
            "FROM ledger_entries WHERE event_id LIKE ? GROUP BY event_id ORDER BY event_id",
            (LEDGER_EVENT_PREFIX + "%",),
        ).fetchall()
    )
    unbalanced = [e for e in events if abs(float(e["net"])) > 1e-6]
    system_rows = get_system_accounts()
    system_total = sum(float(r["cash"]) for r in system_rows)
    player_cash = conn.execute(
        "SELECT COALESCE(SUM(cash), 0) FROM accounts WHERE account_id NOT LIKE 'system:%'"
    ).fetchone()[0]
    return {
        "movement_events": len(events),
        "entry_rows": sum(int(e["entries"]) for e in events),
        "unbalanced_events": unbalanced,
        "system_accounts": system_rows,
        "system_cash": system_total,
        "non_system_cash": float(player_cash),
        "total_cash": float(player_cash) + system_total,
    }


def audit_promotion(promotion_id: str) -> Optional[Dict[str, Any]]:
    """Internal audit view (includes recipients); never expose over player HTTP."""
    row = get_promotion_row(promotion_id)
    if row is None:
        return None
    return {
        "promotion": row,
        "batches": list_batch_rows(promotion_id),
        "opportunities": list_opportunity_rows(promotion_id=promotion_id),
        "decisions": list_decision_rows(promotion_id=promotion_id),
    }


def audit_suppression(suppression_id: str) -> Optional[Dict[str, Any]]:
    """Internal audit view (includes blocked counterparties); never expose over player HTTP."""
    row = get_suppression_row(suppression_id)
    if row is None:
        return None
    return {
        "suppression": row,
        "decisions": list_decision_rows(suppression_id=suppression_id),
    }
