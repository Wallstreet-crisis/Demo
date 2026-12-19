"""SQLite persistence for intelligence mutation accounting, quotes and patches.

All tables are created lazily inside the current room database; the shared
schema module and ``infra/sqlite/news.py`` are intentionally untouched.  Writes
are plain statements (never ``executescript``) so they can run inside the
caller's ``BEGIN IMMEDIATE`` transaction without implicitly committing it.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ifrontier.infra.sqlite.db import get_connection


OP_MUTATE = "MUTATE"
OP_INSPECT = "INSPECT"

# SQLite stores INTEGER as signed 64-bit; integer-cent amounts and unit
# counters must stay inside this range.  Services reject out-of-range pricing
# before calling these writers; the defensive checks here guarantee a stray
# caller gets a clear ValueError instead of a raw OverflowError at bind time.
SQLITE_INT_MIN = -(1 << 63)
SQLITE_INT_MAX = (1 << 63) - 1


def _sqlite_int(value: Any, *, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if number < SQLITE_INT_MIN or number > SQLITE_INT_MAX:
        raise ValueError(f"{name} out of SQLite INTEGER range")
    return number


_TABLES: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS news_mutation_progress (
        account_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        op_type TEXT NOT NULL,
        units INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (account_id, source_id, op_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_mutation_versions (
        variant_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        parent_variant_id TEXT,
        editor_id TEXT NOT NULL,
        depth INTEGER NOT NULL,
        edit_units INTEGER NOT NULL,
        diff_digest TEXT NOT NULL,
        diff_json TEXT NOT NULL,
        units_before INTEGER NOT NULL,
        units_after INTEGER NOT NULL,
        cost_cents INTEGER NOT NULL,
        pricing_json TEXT NOT NULL,
        quote_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_news_mutation_versions_source
        ON news_mutation_versions(source_id, depth)
    """,
    """
    CREATE TABLE IF NOT EXISTS news_mutation_quotes (
        quote_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        account_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        op_type TEXT NOT NULL,
        parent_variant_id TEXT,
        variant_id TEXT,
        layer INTEGER,
        window_start INTEGER,
        window_length INTEGER,
        new_text_digest TEXT,
        parent_text_digest TEXT,
        claim_digest TEXT,
        edit_units INTEGER NOT NULL,
        units_before INTEGER NOT NULL,
        units_after INTEGER NOT NULL,
        cost_cents INTEGER NOT NULL,
        pricing_json TEXT NOT NULL,
        result_digest TEXT,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        consumed_at TEXT,
        consumed_ref TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_variant_claims (
        variant_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        claim_json TEXT NOT NULL,
        claim_text TEXT NOT NULL,
        claim_digest TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_patch_coverage (
        account_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        variant_id TEXT NOT NULL,
        layer INTEGER NOT NULL,
        pos_start INTEGER NOT NULL,
        pos_end INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (account_id, source_id, variant_id, layer, pos_start, pos_end)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_patch_inspections (
        inspection_id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        source_id TEXT NOT NULL,
        variant_id TEXT NOT NULL,
        layer INTEGER NOT NULL,
        window_start INTEGER NOT NULL,
        window_length INTEGER NOT NULL,
        units_charged INTEGER NOT NULL,
        cost_cents INTEGER NOT NULL,
        quote_id TEXT,
        result_digest TEXT NOT NULL,
        result_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'READY',
        ready_at TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_news_patch_inspections_lookup
        ON news_patch_inspections(account_id, variant_id, layer, window_start, window_length)
    """,
)

_DDL_ATTR = "_news_mutation_schema_ready"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema(conn: Optional[sqlite3.Connection] = None) -> sqlite3.Connection:
    """Create the mutation tables once per live connection (transaction-safe)."""
    if conn is None:
        conn = get_connection()
    if getattr(conn, _DDL_ATTR, False):
        return conn
    with conn:
        for statement in _TABLES:
            conn.execute(statement)
        _ensure_inspection_columns(conn)
    try:
        setattr(conn, _DDL_ATTR, True)
    except Exception:
        # Raw sqlite3.Connection does not accept arbitrary attributes; the
        # IF NOT EXISTS statements stay cheap and correct on every call.
        pass
    return conn


def _ensure_inspection_columns(conn: sqlite3.Connection) -> None:
    """Additive migration for delayed inspection state on old rooms."""
    try:
        columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(news_patch_inspections)").fetchall()}
    except sqlite3.OperationalError:
        return
    if not columns:
        return
    if "status" not in columns:
        try:
            conn.execute("ALTER TABLE news_patch_inspections ADD COLUMN status TEXT NOT NULL DEFAULT 'READY'")
        except sqlite3.OperationalError:
            pass
    if "ready_at" not in columns:
        try:
            conn.execute("ALTER TABLE news_patch_inspections ADD COLUMN ready_at TEXT")
        except sqlite3.OperationalError:
            pass


def _fetchone(sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
    conn = ensure_schema()
    row = conn.execute(sql, tuple(params)).fetchone()
    return dict(row) if row is not None else None


def _fetchall(sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    conn = ensure_schema()
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Cumulative progress
# ---------------------------------------------------------------------------


def get_progress(account_id: str, source_id: str, op_type: str) -> int:
    row = _fetchone(
        "SELECT units FROM news_mutation_progress WHERE account_id = ? AND source_id = ? AND op_type = ?",
        (account_id, source_id, op_type),
    )
    return int(row["units"]) if row is not None else 0


def set_progress(account_id: str, source_id: str, op_type: str, units: int) -> None:
    conn = ensure_schema()
    now = _now()
    units_value = _sqlite_int(units, name="units")
    with conn:
        conn.execute(
            """
            INSERT INTO news_mutation_progress (account_id, source_id, op_type, units, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(account_id, source_id, op_type) DO UPDATE SET
                units = excluded.units,
                updated_at = excluded.updated_at
            """,
            (account_id, source_id, op_type, units_value, now),
        )


def list_progress(account_id: str, source_id: Optional[str] = None) -> List[Dict[str, Any]]:
    if source_id is None:
        return _fetchall(
            "SELECT account_id, source_id, op_type, units, updated_at FROM news_mutation_progress "
            "WHERE account_id = ? ORDER BY source_id, op_type",
            (account_id,),
        )
    return _fetchall(
        "SELECT account_id, source_id, op_type, units, updated_at FROM news_mutation_progress "
        "WHERE account_id = ? AND source_id = ? ORDER BY op_type",
        (account_id, source_id),
    )


# ---------------------------------------------------------------------------
# Visible claims (append-only per version)
# ---------------------------------------------------------------------------


def get_claim(variant_id: str) -> Optional[Dict[str, Any]]:
    row = _fetchone(
        "SELECT variant_id, source_id, claim_json, claim_text, claim_digest, created_at "
        "FROM news_variant_claims WHERE variant_id = ?",
        (variant_id,),
    )
    if row is None:
        return None
    try:
        claim = json.loads(row.get("claim_json") or "{}")
    except (TypeError, ValueError):
        claim = {}
    return {
        "variant_id": row["variant_id"],
        "source_id": row["source_id"],
        "claim": claim if isinstance(claim, dict) else {},
        "claim_text": row.get("claim_text") or "",
        "claim_digest": row.get("claim_digest") or "",
        "created_at": row.get("created_at") or "",
    }


def save_claim(variant_id: str, source_id: str, claim: Dict[str, Any], claim_text: str, claim_digest: str) -> None:
    conn = ensure_schema()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO news_variant_claims "
            "(variant_id, source_id, claim_json, claim_text, claim_digest, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (variant_id, source_id, json.dumps(claim or {}, ensure_ascii=False), claim_text or "", claim_digest or "", _now()),
        )


# ---------------------------------------------------------------------------
# Mutation version metadata
# ---------------------------------------------------------------------------


def save_version_meta(
    *,
    variant_id: str,
    source_id: str,
    parent_variant_id: str,
    editor_id: str,
    depth: int,
    edit_units: int,
    diff_digest: str,
    diff_json: str,
    units_before: int,
    units_after: int,
    cost_cents: int,
    pricing_json: str,
    quote_id: str | None,
    created_at: str,
) -> None:
    conn = ensure_schema()
    depth_value = _sqlite_int(depth, name="depth")
    edit_units_value = _sqlite_int(edit_units, name="edit_units")
    units_before_value = _sqlite_int(units_before, name="units_before")
    units_after_value = _sqlite_int(units_after, name="units_after")
    cost_cents_value = _sqlite_int(cost_cents, name="cost_cents")
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO news_mutation_versions (
                variant_id, source_id, parent_variant_id, editor_id, depth, edit_units,
                diff_digest, diff_json, units_before, units_after, cost_cents, pricing_json,
                quote_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                variant_id,
                source_id,
                parent_variant_id,
                editor_id,
                depth_value,
                edit_units_value,
                diff_digest,
                diff_json,
                units_before_value,
                units_after_value,
                cost_cents_value,
                pricing_json,
                quote_id,
                created_at,
            ),
        )


def get_version_meta(variant_id: str) -> Optional[Dict[str, Any]]:
    row = _fetchone("SELECT * FROM news_mutation_versions WHERE variant_id = ?", (variant_id,))
    if row is None:
        return None
    try:
        row["diff"] = json.loads(row.get("diff_json") or "{}")
    except (TypeError, ValueError):
        row["diff"] = {}
    try:
        row["pricing"] = json.loads(row.get("pricing_json") or "{}")
    except (TypeError, ValueError):
        row["pricing"] = {}
    return row


def list_version_meta_by_source(source_id: str) -> List[Dict[str, Any]]:
    return _fetchall(
        "SELECT * FROM news_mutation_versions WHERE source_id = ? ORDER BY depth ASC, created_at ASC",
        (source_id,),
    )


# ---------------------------------------------------------------------------
# Quotes (one-time, expiring, bound to content and cumulative progress)
# ---------------------------------------------------------------------------


def save_quote(quote: Dict[str, Any]) -> None:
    conn = ensure_schema()
    edit_units_value = _sqlite_int(quote["edit_units"], name="edit_units")
    units_before_value = _sqlite_int(quote["units_before"], name="units_before")
    units_after_value = _sqlite_int(quote["units_after"], name="units_after")
    cost_cents_value = _sqlite_int(quote["cost_cents"], name="cost_cents")
    with conn:
        conn.execute(
            """
            INSERT INTO news_mutation_quotes (
                quote_id, kind, account_id, source_id, op_type, parent_variant_id, variant_id,
                layer, window_start, window_length, new_text_digest, parent_text_digest, claim_digest,
                edit_units, units_before, units_after, cost_cents, pricing_json,
                result_digest, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                quote["quote_id"],
                quote["kind"],
                quote["account_id"],
                quote["source_id"],
                quote["op_type"],
                quote.get("parent_variant_id"),
                quote.get("variant_id"),
                quote.get("layer"),
                quote.get("window_start"),
                quote.get("window_length"),
                quote.get("new_text_digest"),
                quote.get("parent_text_digest"),
                quote.get("claim_digest"),
                edit_units_value,
                units_before_value,
                units_after_value,
                cost_cents_value,
                quote["pricing_json"],
                quote.get("result_digest"),
                quote["expires_at"],
                quote["created_at"],
            ),
        )


def get_quote(quote_id: str) -> Optional[Dict[str, Any]]:
    return _fetchone("SELECT * FROM news_mutation_quotes WHERE quote_id = ?", (quote_id,))


def consume_quote(quote_id: str, *, consumed_ref: str, consumed_at: str) -> bool:
    """Atomically mark a quote used; returns False if it was already consumed."""
    conn = ensure_schema()
    with conn:
        cur = conn.execute(
            "UPDATE news_mutation_quotes SET consumed_at = ?, consumed_ref = ? "
            "WHERE quote_id = ? AND consumed_at IS NULL",
            (consumed_at, consumed_ref, quote_id),
        )
    return int(getattr(cur, "rowcount", 0) or 0) > 0


# ---------------------------------------------------------------------------
# Inspection coverage and purchased results
# ---------------------------------------------------------------------------


def list_coverage(account_id: str, source_id: str, variant_id: str, layer: int) -> List[Tuple[int, int]]:
    rows = _fetchall(
        "SELECT pos_start, pos_end FROM news_patch_coverage "
        "WHERE account_id = ? AND source_id = ? AND variant_id = ? AND layer = ? "
        "ORDER BY pos_start ASC, pos_end ASC",
        (account_id, source_id, variant_id, int(layer)),
    )
    return [(int(r["pos_start"]), int(r["pos_end"])) for r in rows]


def add_coverage(account_id: str, source_id: str, variant_id: str, layer: int, intervals: Sequence[Tuple[int, int]]) -> None:
    conn = ensure_schema()
    now = _now()
    with conn:
        for start, end in intervals:
            if int(end) <= int(start):
                continue
            conn.execute(
                "INSERT OR IGNORE INTO news_patch_coverage "
                "(account_id, source_id, variant_id, layer, pos_start, pos_end, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account_id, source_id, variant_id, int(layer), int(start), int(end), now),
            )


def save_inspection(
    *,
    inspection_id: str,
    account_id: str,
    source_id: str,
    variant_id: str,
    layer: int,
    window_start: int,
    window_length: int,
    units_charged: int,
    cost_cents: int,
    quote_id: str | None,
    result_digest: str,
    result_json: str,
    created_at: str,
    status: str = "READY",
    ready_at: str | None = None,
) -> None:
    conn = ensure_schema()
    layer_value = _sqlite_int(layer, name="layer")
    start_value = _sqlite_int(window_start, name="window_start")
    length_value = _sqlite_int(window_length, name="window_length")
    units_value = _sqlite_int(units_charged, name="units_charged")
    cost_value = _sqlite_int(cost_cents, name="cost_cents")
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO news_patch_inspections (
                inspection_id, account_id, source_id, variant_id, layer, window_start,
                window_length, units_charged, cost_cents, quote_id, result_digest,
                result_json, status, ready_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                inspection_id,
                account_id,
                source_id,
                variant_id,
                layer_value,
                start_value,
                length_value,
                units_value,
                cost_value,
                quote_id,
                result_digest,
                result_json,
                str(status or "READY"),
                ready_at,
                created_at,
            ),
        )


def mark_inspection_ready(
    inspection_id: str,
    *,
    result_digest: str,
    result_json: str,
    ready_at: str,
) -> None:
    conn = ensure_schema()
    with conn:
        conn.execute(
            "UPDATE news_patch_inspections SET result_digest = ?, result_json = ?, "
            "status = 'READY', ready_at = ? WHERE inspection_id = ?",
            (str(result_digest), str(result_json), str(ready_at), str(inspection_id)),
        )


def mark_inspection_failed(inspection_id: str, *, reason: str, at: str) -> None:
    conn = ensure_schema()
    payload = json.dumps({"failed": True, "reason": str(reason)[:200]}, ensure_ascii=False)
    with conn:
        conn.execute(
            "UPDATE news_patch_inspections SET result_digest = '', result_json = ?, "
            "status = 'FAILED', ready_at = ? WHERE inspection_id = ? AND status != 'READY'",
            (payload, str(at), str(inspection_id)),
        )


def get_inspection_by_id(inspection_id: str) -> Optional[Dict[str, Any]]:
    row = _fetchone(
        "SELECT * FROM news_patch_inspections WHERE inspection_id = ? LIMIT 1",
        (str(inspection_id),),
    )
    if row is not None:
        try:
            row["result"] = json.loads(row.get("result_json") or "{}")
        except (TypeError, ValueError):
            row["result"] = {}
    return row


def find_inspection(
    account_id: str, variant_id: str, layer: int, window_start: int, window_length: int
) -> Optional[Dict[str, Any]]:
    row = _fetchone(
        "SELECT * FROM news_patch_inspections WHERE account_id = ? AND variant_id = ? AND layer = ? "
        "AND window_start = ? AND window_length = ? ORDER BY created_at DESC LIMIT 1",
        (account_id, variant_id, int(layer), int(window_start), int(window_length)),
    )
    if row is not None:
        try:
            row["result"] = json.loads(row.get("result_json") or "{}")
        except (TypeError, ValueError):
            row["result"] = {}
    return row
