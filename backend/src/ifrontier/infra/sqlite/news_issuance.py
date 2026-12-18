"""Formal news issuance registry (version-specific proof of authorised issue).

Card kind/tags describe the *wrapper*; a formal announcement credential belongs
to one concrete version.  A trusted publisher (company disclosure / published
world fact / system disclosure) records an issuance row for the exact
``variant_id`` it issued.  Player derivatives, hand copies and retellings have
no issuance row and therefore never inherit a formal seal.

The table is additive and created at room initialisation by ``init_schema``.
Read paths that meet an old room without the table simply see no issuance
(conservative: no formal seal) instead of writing.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any
from uuid import uuid4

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
    "NewsIssuanceError",
    "NewsIssuanceConflict",
    "init_news_issuance_schema",
    "ensure_schema",
    "record_issuance",
    "get_issuance",
    "list_issuances_for_card",
]


class NewsIssuanceError(ValueError):
    """Invalid issuance input."""


class NewsIssuanceConflict(NewsIssuanceError):
    """The same version already has an issuance with different semantics."""


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news_issuances (
    issuance_id TEXT PRIMARY KEY,
    variant_id TEXT NOT NULL UNIQUE,
    card_id TEXT NOT NULL,
    issuer_id TEXT NOT NULL,
    issuer_kind TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_ref TEXT,
    scope_json TEXT NOT NULL DEFAULT '{}',
    content_digest TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    supersedes_variant_id TEXT,
    corrects_variant_id TEXT,
    attributes_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_news_issuances_card ON news_issuances(card_id);
CREATE INDEX IF NOT EXISTS idx_news_issuances_issuer ON news_issuances(issuer_id);
CREATE INDEX IF NOT EXISTS idx_news_issuances_source
    ON news_issuances(source_type, source_ref);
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
                "news_issuances",
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="init_news_issuance_schema()",
                readonly=True,
            )
        return
    if not force and _READY_CACHE.contains(conn):
        return
    missing_tables, missing_indexes = _schema_state(conn)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "news_issuances",
                missing_tables,
                in_transaction=True,
                migration="init_news_issuance_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = _schema_state(conn)
    if missing_indexes:
        execute_optional_indexes(conn, _INDEX_STATEMENTS, missing_indexes)
    missing_tables, missing_indexes = _schema_state(conn)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def init_news_issuance_schema() -> None:
    ensure_schema(force=True)


def _canonical(value: Any, *, name: str) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise NewsIssuanceError(f"{name} must be JSON-serializable") from exc


def _clean_text(value: Any, *, name: str, required: bool = False, limit: int = 240) -> str | None:
    if value is None:
        if required:
            raise NewsIssuanceError(f"{name} is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise NewsIssuanceError(f"{name} must be a non-empty string")
    text = value.strip()
    if len(text) > limit:
        raise NewsIssuanceError(f"{name} is too long")
    return text


def _row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    item = dict(row)
    for field in ("scope", "attributes"):
        raw = item.pop(f"{field}_json", "{}")
        try:
            parsed = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            parsed = {}
        item[field] = parsed if isinstance(parsed, dict) else {}
    return item


def get_issuance(variant_id: str) -> dict[str, Any] | None:
    """Return the issuance for one exact version, or None (never creates)."""
    vid = str(variant_id or "").strip()
    if not vid:
        return None
    try:
        row = get_connection().execute(
            "SELECT * FROM news_issuances WHERE variant_id = ? LIMIT 1", (vid,)
        ).fetchone()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return None
    return _row(row)


def list_issuances_for_card(card_id: str) -> list[dict[str, Any]]:
    try:
        rows = get_connection().execute(
            "SELECT * FROM news_issuances WHERE card_id = ? ORDER BY issued_at ASC, rowid ASC",
            (str(card_id),),
        ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return []
    return [item for item in (_row(row) for row in rows) if item is not None]


def record_issuance(
    *,
    variant_id: str,
    card_id: str,
    issuer_id: str,
    issuer_kind: str,
    source_type: str,
    source_ref: str | None = None,
    scope: dict[str, Any] | None = None,
    issued_at: str,
    content_digest: str | None = None,
    supersedes_variant_id: str | None = None,
    corrects_variant_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a version-specific formal issuance idempotently.

    Caller must be a trusted publisher and must already be inside its write
    transaction.  The version must exist and belong to ``card_id``.
    """
    ensure_schema()
    vid = _clean_text(variant_id, name="variant_id", required=True)
    cid = _clean_text(card_id, name="card_id", required=True)
    issuer = _clean_text(issuer_id, name="issuer_id", required=True)
    kind = _clean_text(issuer_kind, name="issuer_kind", required=True)
    src = _clean_text(source_type, name="source_type", required=True)
    ref = _clean_text(source_ref, name="source_ref", required=False)
    when = _clean_text(issued_at, name="issued_at", required=True, limit=64)
    scope_value = dict(scope or {})
    attr_value = dict(attributes or {})
    _canonical(scope_value, name="scope")
    _canonical(attr_value, name="attributes")

    conn = get_connection()
    try:
        variant = conn.execute(
            "SELECT card_id, text, parent_variant_id FROM news WHERE variant_id = ? LIMIT 1",
            (vid,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise SchemaNotInitializedError(
            "news_issuances",
            ["news"],
            in_transaction=in_transaction(conn),
            migration="init_news_issuance_schema()",
        ) from exc
    if variant is None or str(variant["card_id"] or "") != cid:
        raise NewsIssuanceError("issuance variant not found on card")
    digest = content_digest or hashlib.sha256(
        str(variant["text"] or "").encode("utf-8")
    ).hexdigest()
    existing = get_issuance(vid)
    if existing is not None:
        same = (
            str(existing.get("issuer_id") or "") == issuer
            and str(existing.get("issuer_kind") or "") == kind
            and str(existing.get("source_type") or "") == src
            and str(existing.get("source_ref") or "") == (ref or "")
            and str(existing.get("content_digest") or "") == str(digest)
        )
        if not same:
            raise NewsIssuanceConflict(
                "version already has a formal issuance with different semantics"
            )
        return existing

    issuance_id = str(uuid4())
    conn.execute(
        "INSERT INTO news_issuances("
        "issuance_id, variant_id, card_id, issuer_id, issuer_kind, source_type, "
        "source_ref, scope_json, content_digest, issued_at, supersedes_variant_id, "
        "corrects_variant_id, attributes_json, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            issuance_id,
            vid,
            cid,
            issuer,
            kind,
            src,
            ref,
            _canonical(scope_value, name="scope"),
            str(digest),
            when,
            _clean_text(supersedes_variant_id, name="supersedes_variant_id", required=False),
            _clean_text(corrects_variant_id, name="corrects_variant_id", required=False),
            _canonical(attr_value, name="attributes"),
            when,
        ),
    )
    row = get_issuance(vid)
    assert row is not None
    return row
