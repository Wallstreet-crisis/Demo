"""SQLite storage for the narrow "news evidence materials" module.

This module stores **evidence references and their immutable version snapshots**
built on top of the existing intelligence system.  It deliberately does not
duplicate the news/intelligence inventory: the authoritative records remain
``news`` (cards/variants), ``news_deliveries``, ``news_ownership``, ``events``
(contract receipts), ``ledger_entries``/``right_events``, ``chat_messages``
and the attestation tables.  What is stored here is the *evidence relationship*:

``news_evidence_packs``              one immutable pack per owner/purpose
``news_evidence_items``              immutable version snapshots + source groups
``news_evidence_declarations``       "someone said X at T" records (never facts)
``news_evidence_disclosures``        explicit, scoped public/semi-public grants
``news_evidence_contract_bindings``  append-only contract reference records
``news_evidence_case_submissions``   idempotent attestation material adapters

Everything is additive: ``ensure_schema`` creates its tables lazily so the
shared ``schema.py`` initialisation path is never modified.  All timestamps
are ISO-8601 UTC strings supplied by callers from the room's economic clock.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping, Sequence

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
    tables_exist,
)

TABLE_PACKS = "news_evidence_packs"
TABLE_ITEMS = "news_evidence_items"
TABLE_DECLARATIONS = "news_evidence_declarations"
TABLE_DISCLOSURES = "news_evidence_disclosures"
TABLE_BINDINGS = "news_evidence_contract_bindings"
TABLE_SUBMISSIONS = "news_evidence_case_submissions"

TABLES = frozenset(
    {
        TABLE_PACKS,
        TABLE_ITEMS,
        TABLE_DECLARATIONS,
        TABLE_DISCLOSURES,
        TABLE_BINDINGS,
        TABLE_SUBMISSIONS,
    }
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news_evidence_packs (
    pack_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    purpose TEXT NOT NULL DEFAULT 'DISPUTE',
    case_id TEXT,
    contract_id TEXT,
    dispute_ref TEXT,
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    pack_digest TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    source_group_count INTEGER NOT NULL DEFAULT 0,
    independent_group_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(owner_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_packs_owner
    ON news_evidence_packs(owner_id, created_at);
CREATE INDEX IF NOT EXISTS idx_news_evidence_packs_case
    ON news_evidence_packs(case_id);
CREATE INDEX IF NOT EXISTS idx_news_evidence_packs_contract
    ON news_evidence_packs(contract_id);

CREATE TABLE IF NOT EXISTS news_evidence_items (
    item_id TEXT PRIMARY KEY,
    pack_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    evidence_key TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    content_digest TEXT NOT NULL,
    text_digest TEXT,
    source_group TEXT NOT NULL,
    source_group_source TEXT NOT NULL DEFAULT 'derived',
    visibility_class TEXT NOT NULL DEFAULT 'PRIVATE',
    sharing TEXT NOT NULL DEFAULT 'CASE',
    authorized_readers_json TEXT NOT NULL DEFAULT '[]',
    assertion_only INTEGER NOT NULL DEFAULT 0,
    draft INTEGER NOT NULL DEFAULT 0,
    permissions_json TEXT NOT NULL DEFAULT '{}',
    permission_basis_json TEXT NOT NULL DEFAULT '[]',
    obtained_at TEXT,
    delivered_at TEXT,
    disclosed_at TEXT,
    snapshot_json TEXT NOT NULL,
    share_meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(pack_id, position),
    UNIQUE(pack_id, evidence_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_items_pack
    ON news_evidence_items(pack_id, position);
CREATE INDEX IF NOT EXISTS idx_news_evidence_items_kind
    ON news_evidence_items(kind);
CREATE INDEX IF NOT EXISTS idx_news_evidence_items_group
    ON news_evidence_items(source_group);

CREATE TABLE IF NOT EXISTS news_evidence_declarations (
    declaration_id TEXT PRIMARY KEY,
    declared_by TEXT NOT NULL,
    recorded_by TEXT NOT NULL,
    text TEXT NOT NULL,
    declared_at TEXT NOT NULL,
    subject_ref TEXT,
    source_ref TEXT,
    digest TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(recorded_by, request_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_declarations_by
    ON news_evidence_declarations(declared_by);

CREATE TABLE IF NOT EXISTS news_evidence_disclosures (
    disclosure_id TEXT PRIMARY KEY,
    pack_id TEXT NOT NULL,
    granted_by TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_ref TEXT,
    reader_ids_json TEXT NOT NULL DEFAULT '[]',
    item_ids_json TEXT NOT NULL DEFAULT '[]',
    base_pack_digest TEXT NOT NULL,
    base_items_json TEXT NOT NULL DEFAULT '{}',
    base_draft_json TEXT NOT NULL DEFAULT '{}',
    granted_at TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(granted_by, request_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_disclosures_pack
    ON news_evidence_disclosures(pack_id, granted_at);
CREATE INDEX IF NOT EXISTS idx_news_evidence_disclosures_scope
    ON news_evidence_disclosures(scope_type, scope_ref);

CREATE TABLE IF NOT EXISTS news_evidence_contract_bindings (
    binding_id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    pack_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    evidence_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    variant_id TEXT,
    card_id TEXT,
    evidence_ref TEXT,
    version_digest TEXT NOT NULL,
    obtained_at TEXT,
    source_group TEXT NOT NULL,
    terms_digest TEXT,
    contract_status_at_bind TEXT NOT NULL,
    binding_seq INTEGER NOT NULL DEFAULT 1,
    supersedes_binding_id TEXT,
    bound_at TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    permission_basis_json TEXT NOT NULL DEFAULT '[]',
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(contract_id, evidence_key, binding_seq),
    UNIQUE(owner_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_bindings_contract
    ON news_evidence_contract_bindings(contract_id, evidence_key, binding_seq);
CREATE INDEX IF NOT EXISTS idx_news_evidence_bindings_pack
    ON news_evidence_contract_bindings(pack_id);

CREATE TABLE IF NOT EXISTS news_evidence_case_submissions (
    submission_id TEXT PRIMARY KEY,
    pack_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    submitted_by TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    submitted_at TEXT NOT NULL,
    pack_digest TEXT NOT NULL,
    material_ids_json TEXT NOT NULL DEFAULT '[]',
    manifests_json TEXT NOT NULL DEFAULT '{}',
    item_material_map_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(pack_id, case_id, submitted_by, request_key)
);
CREATE INDEX IF NOT EXISTS idx_news_evidence_submissions_case
    ON news_evidence_case_submissions(case_id, submitted_at);
CREATE INDEX IF NOT EXISTS idx_news_evidence_submissions_pack
    ON news_evidence_case_submissions(pack_id);
"""

# Additive, idempotent indexes on the shared event log used by source
# re-verification and holdings/evidence lookups.  The news tables keep their
# own indexes; these only accelerate the read-only JSON lookups that news
# evidence, factual verification and company-disclosure checks perform:
#
# * broadcasts / mutation / ownership / delivery events are looked up by a
#   payload id (``$.variant_id``, ``$.new_variant_id``, ``$.card_id``,
#   ``$.delivery_id``); the old queries filtered
#   ``event_type IN (...) AND json_extract(...) = ?`` and scanned the whole
#   event log for every item.
# * ``settlement_event_id`` and ``disclosure_id`` are the same pattern for
#   execution receipts and approved company disclosures.
#
# Missing indexes (or an old room whose tables predate this revision) simply
# keep the original full-scan plan and return identical results.  The
# statements are applied lazily on the first schema check of a connection, so
# old rooms pick them up without touching ``schema.py``.
#
# Every expression index is partial on ``json_valid(payload_json)``.  SQLite
# validates expression indexes when rows are inserted/updated, so an
# unpredicated ``json_extract`` index would reject legacy/corrupt event rows
# (``malformed JSON``) as soon as ``init_schema()`` prebuilds it.  The predicate
# keeps malformed rows out of the index (and lets old rooms with corrupt rows
# migrate safely); read paths keep their original scan/error fallback.
_EVENT_INDEX_MIGRATIONS = {
    "idx_events_news_variant_id": (
        "CREATE INDEX IF NOT EXISTS idx_events_news_variant_id "
        "ON events(json_extract(payload_json, '$.variant_id')) "
        "WHERE json_valid(payload_json)"
    ),
    "idx_events_news_card_id": (
        "CREATE INDEX IF NOT EXISTS idx_events_news_card_id "
        "ON events(json_extract(payload_json, '$.card_id')) "
        "WHERE json_valid(payload_json)"
    ),
    "idx_events_news_delivery_id": (
        "CREATE INDEX IF NOT EXISTS idx_events_news_delivery_id "
        "ON events(json_extract(payload_json, '$.delivery_id')) "
        "WHERE json_valid(payload_json)"
    ),
    "idx_events_news_new_variant_id": (
        "CREATE INDEX IF NOT EXISTS idx_events_news_new_variant_id "
        "ON events(json_extract(payload_json, '$.new_variant_id')) "
        "WHERE json_valid(payload_json)"
    ),
    "idx_events_news_disclosure_id": (
        "CREATE INDEX IF NOT EXISTS idx_events_news_disclosure_id "
        "ON events(json_extract(payload_json, '$.disclosure_id')) "
        "WHERE json_valid(payload_json)"
    ),
    "idx_events_settlement_event_key": (
        "CREATE INDEX IF NOT EXISTS idx_events_settlement_event_key "
        "ON events(json_extract(payload_json, '$.settlement_event_id')) "
        "WHERE json_valid(payload_json)"
    ),
}

_SCHEMA_TABLE_NAMES = declared_tables(_SCHEMA_SQL)
_SCHEMA_BASE_INDEX_NAMES = declared_indexes(_SCHEMA_SQL)
_TABLE_STATEMENTS, _BASE_INDEX_STATEMENTS = split_table_index_statements(_SCHEMA_SQL)
_INDEX_STATEMENTS: dict[str, str] = {}
for _statement in _BASE_INDEX_STATEMENTS:
    for _name in declared_indexes(_statement):
        _INDEX_STATEMENTS[_name] = _statement
_INDEX_STATEMENTS.update(_EVENT_INDEX_MIGRATIONS)
_REQUIRED_INDEX_NAMES = tuple(_INDEX_STATEMENTS)
# Every additive event-log index requires the shared events table; a room
# without it keeps the original full-scan plan and identical results.
_INDEX_DEPENDENCIES = {name: "events" for name in _EVENT_INDEX_MIGRATIONS}

# Positive per-connection cache; only verified connections outside a
# transaction are added (see schema_guard.ReadyCache).
_READY_CACHE = ReadyCache()


def _schema_state(conn: Any) -> tuple[list[str], list[str]]:
    return missing_objects(
        conn,
        _SCHEMA_TABLE_NAMES,
        _REQUIRED_INDEX_NAMES,
        index_dependencies=_INDEX_DEPENDENCIES,
    )


def tables_ready() -> bool:
    """Read-only probe: are all news-evidence tables present?  No DDL, no commit."""
    return tables_exist(get_connection(), _SCHEMA_TABLE_NAMES)


def schema_ready() -> bool:
    """Read-only probe: tables and applicable indexes present?  No DDL, no commit."""
    return schema_guard.schema_ready(
        get_connection(),
        _SCHEMA_TABLE_NAMES,
        _REQUIRED_INDEX_NAMES,
        index_dependencies=_INDEX_DEPENDENCIES,
    )


def schema_missing() -> tuple[list[str], list[str]]:
    """Read-only probe returning ``(missing_tables, missing_indexes)``."""
    return _schema_state(get_connection())


_JSON_FIELDS: dict[str, tuple[str, ...]] = {
    TABLE_PACKS: ("metadata_json",),
    TABLE_ITEMS: (
        "authorized_readers_json",
        "permissions_json",
        "permission_basis_json",
        "snapshot_json",
        "share_meta_json",
    ),
    TABLE_DECLARATIONS: ("metadata_json",),
    TABLE_DISCLOSURES: ("reader_ids_json", "item_ids_json", "base_items_json", "base_draft_json", "metadata_json"),
    TABLE_BINDINGS: ("snapshot_json", "permission_basis_json", "metadata_json"),
    TABLE_SUBMISSIONS: ("material_ids_json", "manifests_json", "item_material_map_json", "metadata_json"),
}


def ensure_schema(*, readonly: bool = False, force: bool = False) -> None:
    """Create/migrate news-evidence tables/indexes transaction-safely.

    Same contract as :func:`ifrontier.infra.sqlite.attestations.ensure_schema`:
    missing tables inside a caller transaction raise
    :class:`SchemaNotInitializedError` (no ``executescript``/``commit``);
    outside a transaction tables are created atomically and additive indexes
    are migrated best-effort; existing tables only get missing indexes, never
    a commit of the caller's transaction and never a ready-cache entry from
    inside that transaction.  ``readonly=True`` only probes ``sqlite_master``;
    ``force=True`` re-verifies/repairs even with a warm cache.
    """
    conn = get_connection()
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                "news_evidence",
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="schema.init_schema()/init_news_evidence_schema()",
                readonly=True,
            )
        return

    if not force and _READY_CACHE.contains(conn):
        return

    missing_tables, missing_indexes = _schema_state(conn)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "news_evidence",
                missing_tables,
                in_transaction=True,
                migration="schema.init_schema()/init_news_evidence_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = _schema_state(conn)

    if missing_indexes:
        execute_optional_indexes(
            conn,
            _INDEX_STATEMENTS,
            missing_indexes,
            dependencies=_INDEX_DEPENDENCIES,
        )

    missing_tables, missing_indexes = _schema_state(conn)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def init_news_evidence_schema() -> None:
    """Explicit room/migration entry point: verify and repair, bypassing cache."""
    ensure_schema(force=True)


def _prepare_read() -> None:
    """Read path: never create tables or indexes; require tables to exist."""
    conn = get_connection()
    if _READY_CACHE.contains(conn):
        return
    ensure_schema(readonly=True)


def _check_table(table: str) -> str:
    if table not in TABLES:
        raise ValueError(f"unknown news evidence table: {table!r}")
    return table


def _encode(value: Any) -> Any:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return value


def _decode(row: sqlite3.Row | Mapping[str, Any] | None, table: str) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for field in _JSON_FIELDS.get(table, ()):
        raw = out.get(field)
        if isinstance(raw, str):
            try:
                out[field] = json.loads(raw)
            except (TypeError, ValueError):
                out[field] = {} if field.endswith("_json") and "reader" not in field and "ids" not in field else []
        elif raw is None:
            out[field] = {} if field.endswith("_json") and "reader" not in field and "ids" not in field else []
        # Convenience alias without the storage suffix (e.g. ``snapshot_json``
        # -> ``snapshot``) so callers can read typed values directly.
        if field.endswith("_json"):
            out[field[: -len("_json")]] = out[field]
    return out


def _insert(conn: sqlite3.Connection, table: str, values: Mapping[str, Any]) -> None:
    _check_table(table)
    cols = list(values.keys())
    marks = ",".join("?" for _ in cols)
    conn.execute(
        f"INSERT INTO {table}({','.join(cols)}) VALUES ({marks})",
        [_encode(values[col]) for col in cols],
    )


def _insert_no_conflict(conn: sqlite3.Connection, table: str, values: Mapping[str, Any]) -> None:
    """Insert ignoring an identical existing row (used for idempotent retries)."""
    _check_table(table)
    cols = list(values.keys())
    marks = ",".join("?" for _ in cols)
    conn.execute(
        f"INSERT OR IGNORE INTO {table}({','.join(cols)}) VALUES ({marks})",
        [_encode(values[col]) for col in cols],
    )


# ---------------------------------------------------------------------------
# Packs + items
# ---------------------------------------------------------------------------


def insert_pack_with_items(pack: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> None:
    """Atomically persist one pack and all its immutable items."""
    ensure_schema()
    conn = get_connection()
    with conn:
        _insert(conn, TABLE_PACKS, pack)
        for item in items:
            _insert(conn, TABLE_ITEMS, item)


def get_pack(pack_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_PACKS} WHERE pack_id = ?", (str(pack_id or ""),)
    ).fetchone()
    return _decode(row, TABLE_PACKS)


def find_pack_by_key(owner_id: str, request_key: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_PACKS} WHERE owner_id = ? AND request_key = ?",
        (str(owner_id or ""), str(request_key or "")),
    ).fetchone()
    return _decode(row, TABLE_PACKS)


def list_packs(
    *,
    owner_id: str | None = None,
    case_id: str | None = None,
    contract_id: str | None = None,
    purpose: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    _prepare_read()
    clauses: list[str] = []
    params: list[Any] = []
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(str(owner_id))
    if case_id is not None:
        clauses.append("case_id = ?")
        params.append(str(case_id))
    if contract_id is not None:
        clauses.append("contract_id = ?")
        params.append(str(contract_id))
    if purpose is not None:
        clauses.append("purpose = ?")
        params.append(str(purpose).upper())
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(str(since))
    if until is not None:
        clauses.append("created_at <= ?")
        params.append(str(until))
    sql = f"SELECT * FROM {TABLE_PACKS}"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at ASC, pack_id ASC LIMIT ?"
    params.append(int(limit))
    rows = get_connection().execute(sql, tuple(params)).fetchall()
    return [_decode(r, TABLE_PACKS) for r in rows]  # type: ignore[misc]


def list_items(pack_id: str) -> list[dict[str, Any]]:
    _prepare_read()
    rows = get_connection().execute(
        f"SELECT * FROM {TABLE_ITEMS} WHERE pack_id = ? ORDER BY position ASC, item_id ASC",
        (str(pack_id or ""),),
    ).fetchall()
    return [_decode(r, TABLE_ITEMS) for r in rows]  # type: ignore[misc]


def get_item(item_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_ITEMS} WHERE item_id = ?", (str(item_id or ""),)
    ).fetchone()
    return _decode(row, TABLE_ITEMS)


# ---------------------------------------------------------------------------
# Declarations ("someone said X" - never a fact)
# ---------------------------------------------------------------------------


def insert_declaration(values: Mapping[str, Any]) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        _insert(conn, TABLE_DECLARATIONS, values)


def get_declaration(declaration_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_DECLARATIONS} WHERE declaration_id = ?",
        (str(declaration_id or ""),),
    ).fetchone()
    return _decode(row, TABLE_DECLARATIONS)


def find_declaration_by_key(recorded_by: str, request_key: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_DECLARATIONS} WHERE recorded_by = ? AND request_key = ?",
        (str(recorded_by or ""), str(request_key or "")),
    ).fetchone()
    return _decode(row, TABLE_DECLARATIONS)


# ---------------------------------------------------------------------------
# Disclosures (explicit, scoped, retain base draft)
# ---------------------------------------------------------------------------


def insert_disclosure(values: Mapping[str, Any]) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        _insert(conn, TABLE_DISCLOSURES, values)


def get_disclosure(disclosure_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_DISCLOSURES} WHERE disclosure_id = ?",
        (str(disclosure_id or ""),),
    ).fetchone()
    return _decode(row, TABLE_DISCLOSURES)


def find_disclosure_by_key(granted_by: str, request_key: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_DISCLOSURES} WHERE granted_by = ? AND request_key = ?",
        (str(granted_by or ""), str(request_key or "")),
    ).fetchone()
    return _decode(row, TABLE_DISCLOSURES)


def list_disclosures(
    *,
    pack_id: str | None = None,
    scope_type: str | None = None,
    scope_ref: str | None = None,
    granted_by: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    _prepare_read()
    clauses: list[str] = []
    params: list[Any] = []
    if pack_id is not None:
        clauses.append("pack_id = ?")
        params.append(str(pack_id))
    if scope_type is not None:
        clauses.append("scope_type = ?")
        params.append(str(scope_type).upper())
    if scope_ref is not None:
        clauses.append("scope_ref = ?")
        params.append(str(scope_ref))
    if granted_by is not None:
        clauses.append("granted_by = ?")
        params.append(str(granted_by))
    sql = f"SELECT * FROM {TABLE_DISCLOSURES}"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY granted_at ASC, disclosure_id ASC LIMIT ?"
    params.append(int(limit))
    rows = get_connection().execute(sql, tuple(params)).fetchall()
    return [_decode(r, TABLE_DISCLOSURES) for r in rows]  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Contract bindings (append-only, immutable snapshots)
# ---------------------------------------------------------------------------


def insert_bindings(rows: Sequence[Mapping[str, Any]]) -> None:
    """Persist one or more binding rows atomically."""
    if not rows:
        return
    ensure_schema()
    conn = get_connection()
    with conn:
        for row in rows:
            _insert(conn, TABLE_BINDINGS, row)


def get_binding(binding_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_BINDINGS} WHERE binding_id = ?", (str(binding_id or ""),)
    ).fetchone()
    return _decode(row, TABLE_BINDINGS)


def find_binding_by_key(owner_id: str, request_key: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_BINDINGS} WHERE owner_id = ? AND request_key = ?",
        (str(owner_id or ""), str(request_key or "")),
    ).fetchone()
    return _decode(row, TABLE_BINDINGS)


def list_bindings(
    *,
    contract_id: str,
    evidence_key: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    _prepare_read()
    clauses = ["contract_id = ?"]
    params: list[Any] = [str(contract_id or "")]
    if evidence_key is not None:
        clauses.append("evidence_key = ?")
        params.append(str(evidence_key))
    params.append(int(limit))
    rows = get_connection().execute(
        f"SELECT * FROM {TABLE_BINDINGS} WHERE {' AND '.join(clauses)} "
        "ORDER BY evidence_key ASC, binding_seq ASC LIMIT ?",
        tuple(params),
    ).fetchall()
    return [_decode(r, TABLE_BINDINGS) for r in rows]  # type: ignore[misc]


def list_bindings_by_pack(pack_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    _prepare_read()
    rows = get_connection().execute(
        f"SELECT * FROM {TABLE_BINDINGS} WHERE pack_id = ? "
        "ORDER BY bound_at ASC, binding_id ASC LIMIT ?",
        (str(pack_id or ""), int(limit)),
    ).fetchall()
    return [_decode(r, TABLE_BINDINGS) for r in rows]  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Case submissions (attestation material adapter, idempotent)
# ---------------------------------------------------------------------------


def insert_submission(values: Mapping[str, Any]) -> None:
    ensure_schema()
    conn = get_connection()
    with conn:
        _insert(conn, TABLE_SUBMISSIONS, values)


def get_submission(submission_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_SUBMISSIONS} WHERE submission_id = ?",
        (str(submission_id or ""),),
    ).fetchone()
    return _decode(row, TABLE_SUBMISSIONS)


def find_submission(
    *, pack_id: str, case_id: str, submitted_by: str, request_key: str
) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        f"SELECT * FROM {TABLE_SUBMISSIONS} "
        "WHERE pack_id = ? AND case_id = ? AND submitted_by = ? AND request_key = ?",
        (str(pack_id or ""), str(case_id or ""), str(submitted_by or ""), str(request_key or "")),
    ).fetchone()
    return _decode(row, TABLE_SUBMISSIONS)


def list_submissions(
    *, pack_id: str | None = None, case_id: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    _prepare_read()
    clauses: list[str] = []
    params: list[Any] = []
    if pack_id is not None:
        clauses.append("pack_id = ?")
        params.append(str(pack_id))
    if case_id is not None:
        clauses.append("case_id = ?")
        params.append(str(case_id))
    sql = f"SELECT * FROM {TABLE_SUBMISSIONS}"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY submitted_at ASC, submission_id ASC LIMIT ?"
    params.append(int(limit))
    rows = get_connection().execute(sql, tuple(params)).fetchall()
    return [_decode(r, TABLE_SUBMISSIONS) for r in rows]  # type: ignore[misc]


__all__ = [
    "TABLE_PACKS",
    "TABLE_ITEMS",
    "TABLE_DECLARATIONS",
    "TABLE_DISCLOSURES",
    "TABLE_BINDINGS",
    "TABLE_SUBMISSIONS",
    "ensure_schema",
    "init_news_evidence_schema",
    "insert_pack_with_items",
    "get_pack",
    "find_pack_by_key",
    "list_packs",
    "list_items",
    "get_item",
    "insert_declaration",
    "get_declaration",
    "find_declaration_by_key",
    "insert_disclosure",
    "get_disclosure",
    "find_disclosure_by_key",
    "list_disclosures",
    "insert_bindings",
    "get_binding",
    "find_binding_by_key",
    "list_bindings",
    "list_bindings_by_pack",
    "insert_submission",
    "get_submission",
    "find_submission",
    "list_submissions",
]
