"""SQLite storage for structured attestations, cases, challenges and bonds.

This module owns its own tables and lazy schema initialisation so it can be
merged without touching ``infra/sqlite/schema.py``.  Callers should normally go
through :class:`ifrontier.services.attestation_registry.AttestationRegistry`
or :class:`ifrontier.services.attestation_services.AttestationService`; the
helpers here are intentionally thin so the service layer owns transactions,
authorization and economic rules.

Tables
------
``attestation_services``         stable service identities (default NPC / player)
``attestation_quotes``           client requests and service offers
``attestation_cases``            accepted service orders and their state machine
``attestation_materials``        versioned, visibility-scoped working papers
``attestation_claims``           issued statements and their correction chain
``attestation_challenges``       challenge / appeal filings
``attestation_reviews``          reviewer rulings
``attestation_decisions``        persisted adapter decisions (retry-safe)
``attestation_adapter_calls``    one row per actual adapter invocation
``attestation_bond_reservations`` guarantee capacity pledges
``attestation_payments``         real ledger transfers with stable business keys

All timestamps are stored as ISO-8601 UTC strings supplied by callers from the
room's economic clock; this module never calls the wall clock for economic
decisions.
"""

from __future__ import annotations

import json
import sqlite3
import weakref
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.db import get_connection, is_transaction_active

TABLE_SERVICES = "attestation_services"
TABLE_QUOTES = "attestation_quotes"
TABLE_CASES = "attestation_cases"
TABLE_MATERIALS = "attestation_materials"
TABLE_CLAIMS = "attestation_claims"
TABLE_CHALLENGES = "attestation_challenges"
TABLE_REVIEWS = "attestation_reviews"
TABLE_DECISIONS = "attestation_decisions"
TABLE_ADAPTER_CALLS = "attestation_adapter_calls"
TABLE_BOND_RESERVATIONS = "attestation_bond_reservations"
TABLE_PAYMENTS = "attestation_payments"

TABLES = frozenset(
    {
        TABLE_SERVICES,
        TABLE_QUOTES,
        TABLE_CASES,
        TABLE_MATERIALS,
        TABLE_CLAIMS,
        TABLE_CHALLENGES,
        TABLE_REVIEWS,
        TABLE_DECISIONS,
        TABLE_ADAPTER_CALLS,
        TABLE_BOND_RESERVATIONS,
        TABLE_PAYMENTS,
    }
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS attestation_services (
    service_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'PLAYER',
    controller_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    protocol_version TEXT NOT NULL DEFAULT 'attest-v1',
    capabilities_json TEXT NOT NULL DEFAULT '["PERIODIC","EXCEPTION","NO_OBJECTION"]',
    domains_json TEXT NOT NULL DEFAULT '["*"]',
    pricing_json TEXT NOT NULL DEFAULT '{}',
    bond_account TEXT NOT NULL,
    operating_account TEXT NOT NULL,
    liability_limit REAL NOT NULL DEFAULT 0,
    adapter_id TEXT NOT NULL DEFAULT 'offline:deterministic',
    reviewer_service_id TEXT,
    terms_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attestation_quotes (
    quote_id TEXT PRIMARY KEY,
    service_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    object_ref TEXT NOT NULL,
    proposition_id TEXT NOT NULL,
    proposition_text TEXT NOT NULL,
    proposition_definition_json TEXT NOT NULL DEFAULT '{}',
    observation_start TEXT NOT NULL,
    observation_end TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    terms_json TEXT NOT NULL DEFAULT '{}',
    policy_json TEXT NOT NULL DEFAULT '{}',
    adapter_policy_json TEXT NOT NULL DEFAULT '{}',
    pricing_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    responded_at TEXT,
    responded_by TEXT,
    response_note TEXT,
    expires_at TEXT,
    accepted_at TEXT,
    case_id TEXT,
    status_reason TEXT,
    UNIQUE(service_id, client_id, request_key)
);

CREATE TABLE IF NOT EXISTS attestation_cases (
    case_id TEXT PRIMARY KEY,
    quote_id TEXT NOT NULL UNIQUE,
    service_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    fee_payer TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    object_ref TEXT NOT NULL,
    proposition_id TEXT NOT NULL,
    proposition_text TEXT NOT NULL,
    proposition_definition_json TEXT NOT NULL DEFAULT '{}',
    observation_start TEXT NOT NULL,
    observation_end TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    status_reason TEXT,
    terms_json TEXT NOT NULL DEFAULT '{}',
    policy_json TEXT NOT NULL DEFAULT '{}',
    adapter_policy_json TEXT NOT NULL DEFAULT '{}',
    adapter_id TEXT NOT NULL,
    reviewer_service_id TEXT,
    fee REAL NOT NULL DEFAULT 0,
    fee_status TEXT NOT NULL DEFAULT 'NONE',
    guarantee_limit REAL NOT NULL DEFAULT 0,
    guarantee_reserved REAL NOT NULL DEFAULT 0,
    challenge_deposit REAL NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL,
    report_interval_seconds INTEGER,
    periods_total INTEGER NOT NULL DEFAULT 0,
    periods_reported INTEGER NOT NULL DEFAULT 0,
    periods_missing INTEGER NOT NULL DEFAULT 0,
    material_requests INTEGER NOT NULL DEFAULT 0,
    material_requested_at TEXT,
    material_wait_until TEXT,
    triggered_at TEXT,
    trigger_reason TEXT,
    next_report_due_at TEXT,
    challenge_window_seconds INTEGER NOT NULL DEFAULT 0,
    responsibility_period_seconds INTEGER NOT NULL DEFAULT 0,
    report_grace_seconds INTEGER NOT NULL DEFAULT 0,
    report_miss_after_seconds INTEGER NOT NULL DEFAULT 0,
    challenge_deadline TEXT,
    close_at TEXT,
    escrow_account TEXT NOT NULL,
    created_at TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    issued_at TEXT,
    challenged_at TEXT,
    closed_at TEXT,
    superseded_at TEXT,
    superseded_by_case_id TEXT,
    last_tick_at TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(service_id, client_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_attestation_cases_service_status
    ON attestation_cases(service_id, status);
CREATE INDEX IF NOT EXISTS idx_attestation_cases_status
    ON attestation_cases(status);

CREATE TABLE IF NOT EXISTS attestation_materials (
    material_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    root_material_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    submitted_by TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'CLIENT',
    title TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    content_json TEXT NOT NULL DEFAULT '{}',
    digest TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'CASE_PARTIES',
    authorized_readers_json TEXT NOT NULL DEFAULT '[]',
    replaces_material_id TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    related_ref TEXT,
    period_index INTEGER,
    request_key TEXT,
    request_digest TEXT,
    origin TEXT NOT NULL DEFAULT 'CASE',
    challenge_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_attestation_materials_case
    ON attestation_materials(case_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attestation_materials_request
    ON attestation_materials(case_id, request_key) WHERE request_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS attestation_claims (
    claim_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    root_claim_id TEXT NOT NULL,
    issuer_id TEXT NOT NULL,
    signer_id TEXT NOT NULL,
    statement_kind TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    supersedes_claim_id TEXT,
    corrects_claim_id TEXT,
    period_index INTEGER,
    observation_start TEXT NOT NULL,
    observation_end TEXT NOT NULL,
    proposition_id TEXT NOT NULL,
    proposition_text TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    disclosed_at TEXT,
    valid_until TEXT,
    validity_status TEXT NOT NULL DEFAULT 'ACTIVE',
    superseded_at TEXT,
    superseded_by_claim_id TEXT,
    withdrawn_at TEXT,
    visibility TEXT NOT NULL DEFAULT 'CASE_PARTIES',
    authorized_readers_json TEXT NOT NULL DEFAULT '[]',
    investigated INTEGER NOT NULL DEFAULT 1,
    challengeable_until TEXT,
    basis_json TEXT NOT NULL DEFAULT '{}',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    public_summary TEXT NOT NULL DEFAULT '',
    decision_id TEXT,
    decision_key TEXT,
    request_key TEXT,
    request_digest TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attestation_claims_case
    ON attestation_claims(case_id, issued_at);
CREATE INDEX IF NOT EXISTS idx_attestation_claims_root
    ON attestation_claims(root_claim_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_attestation_claims_decision
    ON attestation_claims(decision_key) WHERE decision_key IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_attestation_claims_request
    ON attestation_claims(case_id, request_key) WHERE request_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS attestation_challenges (
    challenge_id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    claim_id TEXT,
    challenger_id TEXT NOT NULL,
    grounds TEXT NOT NULL,
    status TEXT NOT NULL,
    review_level INTEGER NOT NULL DEFAULT 1,
    parent_challenge_id TEXT,
    reviewer_id TEXT,
    deposit_amount REAL NOT NULL DEFAULT 0,
    deposit_paid INTEGER NOT NULL DEFAULT 0,
    deposit_status TEXT NOT NULL DEFAULT 'NONE',
    materials_json TEXT NOT NULL DEFAULT '[]',
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    accepted_at TEXT,
    review_due_at TEXT,
    ruled_at TEXT,
    ruling TEXT,
    ruling_reason TEXT,
    ruling_json TEXT NOT NULL DEFAULT '{}',
    final INTEGER NOT NULL DEFAULT 0,
    appeal_deadline TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(case_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_attestation_challenges_case
    ON attestation_challenges(case_id, status);

CREATE TABLE IF NOT EXISTS attestation_reviews (
    review_id TEXT PRIMARY KEY,
    challenge_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    claim_id TEXT,
    review_level INTEGER NOT NULL DEFAULT 1,
    reviewer_id TEXT NOT NULL,
    decision_key TEXT NOT NULL UNIQUE,
    outcome TEXT NOT NULL,
    new_conclusion TEXT,
    reason TEXT NOT NULL DEFAULT '',
    adapter_call_id TEXT,
    reviewed_at TEXT NOT NULL,
    basis_json TEXT NOT NULL DEFAULT '{}',
    final INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_attestation_reviews_challenge
    ON attestation_reviews(challenge_id);

CREATE TABLE IF NOT EXISTS attestation_decisions (
    decision_id TEXT PRIMARY KEY,
    decision_key TEXT NOT NULL UNIQUE,
    case_id TEXT NOT NULL,
    period_index INTEGER,
    decision_type TEXT NOT NULL,
    status TEXT NOT NULL,
    adapter_id TEXT NOT NULL,
    input_digest TEXT NOT NULL,
    input_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    material_round INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    committed_claim_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_attestation_decisions_case
    ON attestation_decisions(case_id, decision_type);

CREATE TABLE IF NOT EXISTS attestation_adapter_calls (
    call_id TEXT PRIMARY KEY,
    decision_key TEXT NOT NULL,
    adapter_id TEXT NOT NULL,
    case_id TEXT,
    period_index INTEGER,
    decision_type TEXT NOT NULL DEFAULT 'REPORT',
    input_digest TEXT NOT NULL,
    outcome TEXT NOT NULL,
    error TEXT,
    called_at TEXT NOT NULL,
    duration_ms REAL,
    result_digest TEXT
);
CREATE INDEX IF NOT EXISTS idx_attestation_adapter_calls_case
    ON attestation_adapter_calls(case_id, called_at);

CREATE TABLE IF NOT EXISTS attestation_bond_reservations (
    reservation_id TEXT PRIMARY KEY,
    service_id TEXT NOT NULL,
    bond_account TEXT NOT NULL,
    ref_kind TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    amount REAL NOT NULL,
    consumed_amount REAL NOT NULL DEFAULT 0,
    released_amount REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at TEXT NOT NULL,
    closed_at TEXT,
    note TEXT,
    UNIQUE(ref_kind, ref_id)
);
CREATE INDEX IF NOT EXISTS idx_attestation_bond_reservations_account
    ON attestation_bond_reservations(bond_account, status);

CREATE TABLE IF NOT EXISTS attestation_payments (
    payment_id TEXT PRIMARY KEY,
    payment_key TEXT NOT NULL UNIQUE,
    case_id TEXT,
    challenge_id TEXT,
    kind TEXT NOT NULL,
    from_account TEXT NOT NULL,
    to_account TEXT NOT NULL,
    amount REAL NOT NULL,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'APPLIED',
    created_at TEXT NOT NULL,
    note TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_attestation_payments_case
    ON attestation_payments(case_id);
"""

# Additive read-path indexes for rooms created before this revision.  They are
# ordinary ``CREATE INDEX IF NOT EXISTS`` statements: no table data, history or
# write semantics change, and every query keeps its old scan fallback so a
# missing index (or an old SQLite build) returns exactly the same rows.
#
# * ``idx_attestation_cases_open``: the scheduler iterates only non-terminal
#   cases in insertion order.  The partial index lets SQLite skip closed and
#   superseded cases entirely (the query in ``tick`` uses the same literal
#   predicate, which SQLite requires for partial-index matching).
# * ``idx_events_event_type``: credit-history service lifecycle reads filter
#   ``events`` by ``event_type IN (...)``; without it that lookup scans the
#   whole event log.  ``events`` is created by room bootstrap before any
#   attestation call; if an unusual test room has no ``events`` table the
#   statement is skipped and the old scan path is used.
_INDEX_MIGRATIONS = (
    "CREATE INDEX IF NOT EXISTS idx_attestation_cases_open "
    "ON attestation_cases(created_at) WHERE status NOT IN ('CLOSED', 'SUPERSEDED')",
    "CREATE INDEX IF NOT EXISTS idx_events_event_type ON events(event_type)",
)

# Connections on which this process has already verified/created the schema.
# A positive per-connection cache avoids repeating the sqlite_master probe
# (and the additive index DDL) on every store helper call -- including calls
# inside a contract rule transaction.  Closed/reopened connections are not in
# the set, so old rooms still get their lazy migration.  The cache only skips
# *checking*: tables are never dropped, and if the additive index DDL were to
# roll back with an outer transaction the read paths keep their scan fallback
# (results unchanged; the index is re-attempted after a reconnect).
_READY_CONNECTIONS: "weakref.WeakSet[Any]" = weakref.WeakSet()


def _ensure_read_indexes(conn: Any) -> bool:
    ok = True
    for statement in _INDEX_MIGRATIONS:
        try:
            conn.execute(statement)
        except sqlite3.Error:
            # e.g. an old room without the shared ``events`` table, or a
            # read-only database; the read paths keep their scan fallback.
            ok = False
            continue
    if not is_transaction_active():
        conn.commit()
    return ok


def ensure_schema() -> None:
    """Create attestation tables/indexes when this room does not have them yet.

    Idempotent and additive: existing rows, other tables and the shared
    ``schema.py`` initialisation path are never modified.  The first call on a
    connection performs the cheap ``sqlite_master`` lookup, creates the tables
    when absent and lazily adds the read-path indexes to old rooms; later calls
    on the same connection are a no-op.  The tables are never dropped, so a
    positive cache cannot hide a missing table; a room that has no
    ``events`` table simply keeps the old scan fallback for the event index.
    """
    conn = get_connection()
    if conn in _READY_CONNECTIONS:
        return
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'attestation_cases'"
    ).fetchone()
    if row is None:
        conn.executescript(_SCHEMA_SQL)
        conn.commit()
    _ensure_read_indexes(conn)
    _READY_CONNECTIONS.add(conn)


def init_attestation_schema() -> None:
    """Public alias used by room/scenario bootstrappers."""
    ensure_schema()


def _check_table(table: str) -> str:
    if table not in TABLES:
        raise ValueError(f"unknown attestation table: {table!r}")
    return table


def _encode_value(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if isinstance(value, bool):
        return 1 if value else 0
    return value


def insert_row(table: str, values: Mapping[str, Any]) -> None:
    """Insert one row; dict/list values are stored as canonical JSON."""
    _check_table(table)
    ensure_schema()
    if not values:
        raise ValueError("no values supplied")
    cols = list(values.keys())
    marks = ",".join("?" for _ in cols)
    sql = f"INSERT INTO {table}({','.join(cols)}) VALUES ({marks})"
    params = [_encode_value(values[col]) for col in cols]
    conn = get_connection()
    with conn:
        conn.execute(sql, params)


def update_row(table: str, key_col: str, key: Any, values: Mapping[str, Any]) -> int:
    """Update row(s) by a key column; returns affected row count."""
    _check_table(table)
    ensure_schema()
    if not values:
        return 0
    assignments = ",".join(f"{col} = ?" for col in values.keys())
    sql = f"UPDATE {table} SET {assignments} WHERE {key_col} = ?"
    params = [_encode_value(v) for v in values.values()] + [key]
    conn = get_connection()
    with conn:
        cur = conn.execute(sql, params)
    return int(cur.rowcount or 0)


def get_row(table: str, key_col: str, key: Any) -> dict[str, Any] | None:
    _check_table(table)
    ensure_schema()
    row = get_connection().execute(
        f"SELECT * FROM {table} WHERE {key_col} = ?", (key,)
    ).fetchone()
    return dict(row) if row is not None else None


def list_rows(
    table: str,
    *,
    where: str = "",
    params: Sequence[Any] = (),
    order_by: str = "",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    _check_table(table)
    ensure_schema()
    sql = f"SELECT * FROM {table}"
    if where:
        sql += f" WHERE {where}"
    if order_by:
        sql += f" ORDER BY {order_by}"
    if limit is not None:
        sql += " LIMIT ?"
    args = list(params)
    if limit is not None:
        args.append(int(limit))
    rows = get_connection().execute(sql, tuple(args)).fetchall()
    return [dict(row) for row in rows]


def count_rows(table: str, *, where: str = "", params: Sequence[Any] = ()) -> int:
    _check_table(table)
    ensure_schema()
    sql = f"SELECT COUNT(*) AS n FROM {table}"
    if where:
        sql += f" WHERE {where}"
    row = get_connection().execute(sql, tuple(params)).fetchone()
    return int(row["n"]) if row is not None else 0


def _decode_json(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return default
    return parsed


def decode_row(row: Mapping[str, Any] | None, *, json_fields: Iterable[str] = ()) -> dict[str, Any] | None:
    """Return a dict copy with the listed ``*_json`` columns decoded."""
    if row is None:
        return None
    out = dict(row)
    for field in json_fields:
        out[field] = _decode_json(out.get(field), {})
    return out


def decode_json(value: Any, default: Any = None) -> Any:
    """Decode a JSON text column; returns ``default`` for invalid values."""
    return _decode_json(value, default)


def canonical_json(value: Any) -> str:
    """Canonical JSON text used for digests and equality checks."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def is_integrity_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.IntegrityError)
