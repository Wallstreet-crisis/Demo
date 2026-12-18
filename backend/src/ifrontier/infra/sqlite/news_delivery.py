"""Persistence for the unified intelligence-delivery boundary.

Three additive tables sit next to the existing ``news_deliveries`` rows:

* ``news_delivery_plans`` -- an author/host authored delivery plan keyed by a
  stable business id (never stored in ``truth_payload`` so bots cannot read
  hidden audiences);
* ``news_delivery_steps`` -- one row per authored step with its terminal status,
  candidate/shortfall explanation and clue lifecycle times
  (``produced_at`` -> ``delivered_at`` -> ``effective_at`` -> ``published_at``);
* ``news_delivery_receipts`` -- one row per actually delivered (plan, step,
  variant, recipient), giving the authoritative "who actually received what"
  record and making retries idempotent.

Read paths never create tables.  Writes join the caller's transaction.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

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

PLAN_STATUSES = ("ACTIVE", "COMPLETED", "PARTIAL", "ABORTED")
STEP_STATUSES = (
    "PENDING",
    "DELIVERED",
    "PARTIAL",
    "UNFILLED",
    "SUPPRESSED",
    "ABORTED",
    "SKIPPED",
    "ERROR",
)
TERMINAL_STEP_STATUSES = frozenset(
    {"DELIVERED", "PARTIAL", "UNFILLED", "SUPPRESSED", "ABORTED", "SKIPPED", "ERROR"}
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news_delivery_plans (
    plan_id TEXT PRIMARY KEY,
    story_key TEXT NOT NULL,
    owner_card_id TEXT,
    plan_json TEXT NOT NULL,
    abort_if_json TEXT NOT NULL DEFAULT '[]',
    t0 TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'COMPLETED', 'PARTIAL', 'ABORTED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS news_delivery_plans_owner
    ON news_delivery_plans(owner_card_id);
CREATE INDEX IF NOT EXISTS news_delivery_plans_story
    ON news_delivery_plans(story_key);

CREATE TABLE IF NOT EXISTS news_delivery_steps (
    plan_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    target_card_id TEXT NOT NULL,
    version_role TEXT NOT NULL DEFAULT 'success'
        CHECK (version_role IN ('success', 'failure', 'first')),
    channel TEXT NOT NULL DEFAULT 'private'
        CHECK (channel IN ('private', 'promotion', 'broadcast')),
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'DELIVERED', 'PARTIAL', 'UNFILLED',
                          'SUPPRESSED', 'ABORTED', 'SKIPPED', 'ERROR')),
    decision_json TEXT NOT NULL DEFAULT '{}',
    produced_at TEXT,
    delivered_at TEXT,
    effective_at TEXT,
    published_at TEXT,
    variant_id TEXT,
    delivered_count INTEGER NOT NULL DEFAULT 0,
    shortfall INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (plan_id, step_id)
);
CREATE INDEX IF NOT EXISTS news_delivery_steps_card
    ON news_delivery_steps(target_card_id, version_role);
CREATE INDEX IF NOT EXISTS news_delivery_steps_status
    ON news_delivery_steps(status, plan_id);

CREATE TABLE IF NOT EXISTS news_delivery_receipts (
    receipt_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    card_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,
    delivery_reason TEXT NOT NULL,
    visibility_level TEXT NOT NULL DEFAULT 'PRIVATE',
    selection_source TEXT,
    is_new INTEGER NOT NULL DEFAULT 0,
    produced_at TEXT,
    delivered_at TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(plan_id, step_id, variant_id, user_id)
);
CREATE INDEX IF NOT EXISTS news_delivery_receipts_user
    ON news_delivery_receipts(user_id, delivered_at);
CREATE INDEX IF NOT EXISTS news_delivery_receipts_variant
    ON news_delivery_receipts(variant_id);
CREATE INDEX IF NOT EXISTS news_delivery_receipts_plan
    ON news_delivery_receipts(plan_id, variant_id, user_id);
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


def _schema_state(conn: Any) -> tuple[list[str], list[str]]:
    return missing_objects(conn, _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES)


def ensure_schema(*, readonly: bool = False, force: bool = False) -> None:
    conn = get_connection()
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                "news_delivery",
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="init_news_delivery_schema()",
                readonly=True,
            )
        return
    if not force and _READY_CACHE.contains(conn):
        return
    missing_tables, missing_indexes = _schema_state(conn)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "news_delivery",
                missing_tables,
                in_transaction=True,
                migration="init_news_delivery_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = _schema_state(conn)
    if missing_indexes:
        execute_optional_indexes(conn, _INDEX_STATEMENTS, missing_indexes)
    missing_tables, missing_indexes = _schema_state(conn)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def init_news_delivery_schema() -> None:
    ensure_schema(force=True)


def schema_ready() -> bool:
    try:
        return schema_guard.schema_ready(
            get_connection(), _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES
        )
    except sqlite3.OperationalError:
        return False


def _prepare_read() -> None:
    conn = get_connection()
    if _READY_CACHE.contains(conn):
        return
    ensure_schema(readonly=True)


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _json_obj(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _plan_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["plan"] = _json_obj(data.pop("plan_json", "{}"))
    data["abort_if"] = _json_list(data.pop("abort_if_json", "[]"))
    return data


def _step_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["decision"] = _json_obj(data.pop("decision_json", "{}"))
    data["delivered_count"] = int(data.get("delivered_count") or 0)
    data["shortfall"] = int(data.get("shortfall") or 0)
    return data


def _receipt_dict(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["is_new"] = bool(data.get("is_new"))
    return data


# --- Plans ---------------------------------------------------------------------


def insert_plan(
    *,
    plan_id: str,
    story_key: str,
    owner_card_id: str | None,
    plan_json: str,
    abort_if_json: str,
    t0: str | None,
    status: str,
    now: str,
) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO news_delivery_plans("
            "plan_id, story_key, owner_card_id, plan_json, abort_if_json, t0, status, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan_id, story_key, owner_card_id, plan_json, abort_if_json, t0, status, now, now
            ),
        )


def get_plan(plan_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        "SELECT * FROM news_delivery_plans WHERE plan_id = ?", (str(plan_id),)
    ).fetchone()
    return _plan_dict(row) if row is not None else None


def get_plan_by_owner(card_id: str) -> dict[str, Any] | None:
    try:
        _prepare_read()
        row = get_connection().execute(
            "SELECT * FROM news_delivery_plans WHERE owner_card_id = ? "
            "ORDER BY created_at ASC, plan_id ASC LIMIT 1",
            (str(card_id),),
        ).fetchone()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return None
    return _plan_dict(row) if row is not None else None


def list_plans() -> list[dict[str, Any]]:
    try:
        _prepare_read()
        rows = get_connection().execute(
            "SELECT * FROM news_delivery_plans ORDER BY created_at ASC, plan_id ASC"
        ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return []
    return [_plan_dict(row) for row in rows]


def update_plan_status(plan_id: str, status: str, *, t0: str | None = None, now: str) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        if t0 is not None:
            conn.execute(
                "UPDATE news_delivery_plans SET status = ?, t0 = ?, updated_at = ? WHERE plan_id = ?",
                (status, t0, now, str(plan_id)),
            )
        else:
            conn.execute(
                "UPDATE news_delivery_plans SET status = ?, updated_at = ? WHERE plan_id = ?",
                (status, now, str(plan_id)),
            )


# --- Steps ---------------------------------------------------------------------


def insert_step(
    *,
    plan_id: str,
    step_id: str,
    target_card_id: str,
    version_role: str,
    channel: str,
    now: str,
) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO news_delivery_steps("
            "plan_id, step_id, target_card_id, version_role, channel, status, "
            "decision_json, delivered_count, shortfall, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, 'PENDING', '{}', 0, 0, ?, ?)",
            (str(plan_id), str(step_id), str(target_card_id), version_role, channel, now, now),
        )


def get_step(plan_id: str, step_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        "SELECT * FROM news_delivery_steps WHERE plan_id = ? AND step_id = ?",
        (str(plan_id), str(step_id)),
    ).fetchone()
    return _step_dict(row) if row is not None else None


def list_steps(plan_id: str) -> list[dict[str, Any]]:
    _prepare_read()
    rows = get_connection().execute(
        "SELECT * FROM news_delivery_steps WHERE plan_id = ? ORDER BY rowid ASC",
        (str(plan_id),),
    ).fetchall()
    return [_step_dict(row) for row in rows]


def list_steps_for_card(
    card_id: str, *, version_role: str | None = None
) -> list[dict[str, Any]]:
    try:
        _prepare_read()
        if version_role is None:
            rows = get_connection().execute(
                "SELECT * FROM news_delivery_steps WHERE target_card_id = ? ORDER BY rowid ASC",
                (str(card_id),),
            ).fetchall()
        else:
            rows = get_connection().execute(
                "SELECT * FROM news_delivery_steps WHERE target_card_id = ? "
                "AND version_role = ? ORDER BY rowid ASC",
                (str(card_id), str(version_role)),
            ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return []
    return [_step_dict(row) for row in rows]


def update_step(
    plan_id: str,
    step_id: str,
    *,
    status: str,
    decision: dict[str, Any] | None = None,
    produced_at: str | None = None,
    delivered_at: str | None = None,
    effective_at: str | None = None,
    published_at: str | None = None,
    variant_id: str | None = None,
    delivered_count: int | None = None,
    shortfall: int | None = None,
    reason: str | None = None,
    now: str,
) -> None:
    """Update progress columns; fields passed as ``None`` keep their first value."""
    ensure_schema()
    conn = get_connection()
    with conn:
        current = conn.execute(
            "SELECT * FROM news_delivery_steps WHERE plan_id = ? AND step_id = ?",
            (str(plan_id), str(step_id)),
        ).fetchone()
        if current is None:
            raise ValueError("delivery step not found")
        cur = _step_dict(current)

        def _pick(name: str, value: Any) -> Any:
            return value if value is not None else cur.get(name)

        conn.execute(
            "UPDATE news_delivery_steps SET status = ?, decision_json = ?, produced_at = ?, "
            "delivered_at = ?, effective_at = ?, published_at = ?, variant_id = ?, "
            "delivered_count = ?, shortfall = ?, reason = ?, updated_at = ? "
            "WHERE plan_id = ? AND step_id = ?",
            (
                status,
                json.dumps(
                    decision if decision is not None else cur.get("decision") or {},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ),
                _pick("produced_at", produced_at),
                _pick("delivered_at", delivered_at),
                _pick("effective_at", effective_at),
                _pick("published_at", published_at),
                _pick("variant_id", variant_id),
                int(_pick("delivered_count", delivered_count) or 0),
                int(_pick("shortfall", shortfall) or 0),
                _pick("reason", reason),
                now,
                str(plan_id),
                str(step_id),
            ),
        )


# --- Receipts ------------------------------------------------------------------


def insert_receipt(
    *,
    receipt_id: str,
    plan_id: str,
    step_id: str,
    card_id: str,
    variant_id: str,
    user_id: str,
    delivery_id: str,
    channel: str,
    delivery_reason: str,
    visibility_level: str,
    selection_source: str | None,
    is_new: bool,
    produced_at: str | None,
    delivered_at: str,
    effective_at: str,
    now: str,
) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO news_delivery_receipts("
            "receipt_id, plan_id, step_id, card_id, variant_id, user_id, delivery_id, "
            "channel, delivery_reason, visibility_level, selection_source, is_new, "
            "produced_at, delivered_at, effective_at, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                receipt_id, str(plan_id), str(step_id), str(card_id), str(variant_id),
                str(user_id), str(delivery_id or ""), channel, delivery_reason,
                visibility_level, selection_source, 1 if is_new else 0, produced_at,
                delivered_at, effective_at, now,
            ),
        )


def get_receipt(
    plan_id: str, step_id: str, variant_id: str, user_id: str
) -> dict[str, Any] | None:
    try:
        _prepare_read()
        row = get_connection().execute(
            "SELECT * FROM news_delivery_receipts WHERE plan_id = ? AND step_id = ? "
            "AND variant_id = ? AND user_id = ?",
            (str(plan_id), str(step_id), str(variant_id), str(user_id)),
        ).fetchone()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return None
    return _receipt_dict(row) if row is not None else None


def find_plan_receipt(plan_id: str, variant_id: str, user_id: str) -> dict[str, Any] | None:
    """Any prior targeted receipt for this variant/recipient inside the plan."""
    try:
        _prepare_read()
        row = get_connection().execute(
            "SELECT * FROM news_delivery_receipts WHERE plan_id = ? AND variant_id = ? "
            "AND user_id = ? AND channel != 'broadcast' "
            "ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (str(plan_id), str(variant_id), str(user_id)),
        ).fetchone()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return None
    return _receipt_dict(row) if row is not None else None


def list_receipts(
    *,
    plan_id: str | None = None,
    step_id: str | None = None,
    user_id: str | None = None,
    variant_id: str | None = None,
) -> list[dict[str, Any]]:
    try:
        _prepare_read()
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("plan_id", plan_id), ("step_id", step_id),
            ("user_id", user_id), ("variant_id", variant_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(str(value))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = get_connection().execute(
            f"SELECT * FROM news_delivery_receipts{where} "
            "ORDER BY delivered_at ASC, rowid ASC",
            tuple(params),
        ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return []
    return [_receipt_dict(row) for row in rows]


def get_step_receipts(plan_id: str, step_id: str) -> list[dict[str, Any]]:
    return list_receipts(plan_id=plan_id, step_id=step_id)


def list_receipts_for_plan(plan_id: str) -> list[dict[str, Any]]:
    return list_receipts(plan_id=plan_id)
