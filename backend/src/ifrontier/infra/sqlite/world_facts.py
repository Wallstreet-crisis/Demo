"""Room-local storage for generic world facts and plot candidates.

Three append-only/progress tables live in the room's ``ledger.db``:

* ``world_fact_records`` - one row per version of a logical world fact.  A
  version is either ``CANDIDATE`` (a future branch that has not happened),
  ``OCCURRED`` (it happened in the world, internally known) or ``RETRACTED``
  (withdrawn / determined not to have happened).  Rows are never updated or
  deleted: corrections and retractions append a new version and keep the
  previous version, its occurrence time and (for facts that were already
  public) its public report.
* ``world_fact_publications`` - public reports attached to a specific fact
  version.  A publication records the public entitlement time
  (``disclosed_at``), the report-to-fact relation and the concrete news
  card/variant that carried it.  Internal facts never become public merely
  because a version was recorded.
* ``world_plot_candidates`` - authored future branches (existing scenario
  news cards) and the premises that must hold for them.  This is progress
  state, not historical truth; the append-only history of plot decisions is
  written to the existing ``events`` table by the service layer.

Nothing in this module changes ``schema.py``: ``init_world_facts_schema`` is
idempotent and the service layer calls it lazily on first use.  No industry
specific rule is encoded here; ``kind``/``subject``/``scope`` are caller data.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Sequence

from ifrontier.infra.sqlite.db import get_connection

RECORD_STATUSES = ("CANDIDATE", "OCCURRED", "RETRACTED")
RECORD_RELATIONS = ("NEW", "RESOLVES_CANDIDATE", "CORRECTION", "RETRACTION")
PUBLICATION_RELATIONS = ("REPORTS", "CORRECTS", "RETRACTS", "CONTRADICTS")
CANDIDATE_MODES = ("CANCEL", "DEFER", "SUBSTITUTE")
CANDIDATE_OUTCOMES = (
    "PENDING",
    "READY",
    "DEFERRED",
    "CANCELLED",
    "SUBSTITUTED",
    "SUCCESS",
    "FAILURE",
)
TERMINAL_CANDIDATE_OUTCOMES = frozenset({"CANCELLED", "SUBSTITUTED", "SUCCESS", "FAILURE"})


class WorldFactStoreError(ValueError):
    """Base error for invalid world-fact storage operations."""


class WorldFactStoreConflictError(WorldFactStoreError):
    """A fact/version/publication identity was replayed with different semantics."""


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _ensure_schema() -> None:
    conn = get_connection()
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='world_fact_records'"
    ).fetchone()
    if exists is None:
        init_world_facts_schema()


def init_world_facts_schema() -> None:
    """Create world-fact tables if missing.  Safe to call repeatedly."""
    conn = get_connection()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS world_fact_records (
            record_id TEXT PRIMARY KEY,
            fact_key TEXT NOT NULL,
            version INTEGER NOT NULL,
            kind TEXT NOT NULL,
            subject TEXT NOT NULL,
            scope_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL CHECK (status IN ('CANDIDATE', 'OCCURRED', 'RETRACTED')),
            occurred_at TEXT,
            planned_at TEXT,
            recorded_at TEXT NOT NULL,
            source_type TEXT NOT NULL,
            source_ref TEXT,
            attributes_json TEXT NOT NULL DEFAULT '{}',
            evidence_json TEXT NOT NULL DEFAULT '{}',
            supersedes_record_id TEXT,
            relation TEXT NOT NULL DEFAULT 'NEW'
                CHECK (relation IN ('NEW', 'RESOLVES_CANDIDATE', 'CORRECTION', 'RETRACTION')),
            UNIQUE(fact_key, version)
        );
        CREATE INDEX IF NOT EXISTS world_fact_records_key_version
            ON world_fact_records(fact_key, version);
        CREATE INDEX IF NOT EXISTS world_fact_records_status
            ON world_fact_records(status, recorded_at);

        CREATE TABLE IF NOT EXISTS world_fact_publications (
            publication_id TEXT PRIMARY KEY,
            public_fact_id TEXT NOT NULL,
            fact_key TEXT NOT NULL,
            fact_record_id TEXT NOT NULL,
            fact_version INTEGER NOT NULL,
            relation TEXT NOT NULL
                CHECK (relation IN ('REPORTS', 'CORRECTS', 'RETRACTS', 'CONTRADICTS')),
            disclosed_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            approved_by TEXT NOT NULL,
            news_card_id TEXT,
            news_variant_id TEXT,
            summary TEXT NOT NULL DEFAULT '',
            market_reference_json TEXT NOT NULL DEFAULT '{}',
            public_attributes_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(fact_record_id, relation)
        );
        CREATE INDEX IF NOT EXISTS world_fact_publications_key_time
            ON world_fact_publications(fact_key, disclosed_at);
        CREATE INDEX IF NOT EXISTS world_fact_publications_variant
            ON world_fact_publications(news_variant_id);

        CREATE TABLE IF NOT EXISTS world_plot_candidates (
            candidate_id TEXT PRIMARY KEY,
            card_id TEXT NOT NULL UNIQUE,
            premises_json TEXT NOT NULL DEFAULT '[]',
            on_premise_failure TEXT NOT NULL DEFAULT 'CANCEL'
                CHECK (on_premise_failure IN ('CANCEL', 'DEFER', 'SUBSTITUTE')),
            defer_seconds INTEGER,
            substitute_fact_key TEXT,
            deadline_at TEXT,
            outcome TEXT NOT NULL DEFAULT 'PENDING'
                CHECK (outcome IN ('PENDING', 'READY', 'DEFERRED', 'CANCELLED', 'SUBSTITUTED', 'SUCCESS', 'FAILURE')),
            reasons_json TEXT NOT NULL DEFAULT '[]',
            defer_count INTEGER NOT NULL DEFAULT 0,
            last_evaluated_at TEXT,
            recorded_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS world_plot_candidates_outcome
            ON world_plot_candidates(outcome, card_id);
        """
    )


# --- Fact version records (append-only) --------------------------------------


def get_latest_fact_record(fact_key: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT *, rowid AS record_rowid FROM world_fact_records "
        "WHERE fact_key = ? ORDER BY version DESC LIMIT 1",
        (str(fact_key),),
    ).fetchone()
    return _row(row)


def get_fact_record(record_id: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT *, rowid AS record_rowid FROM world_fact_records WHERE record_id = ?",
        (str(record_id),),
    ).fetchone()
    return _row(row)


def get_fact_record_by_version(fact_key: str, version: int) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT *, rowid AS record_rowid FROM world_fact_records "
        "WHERE fact_key = ? AND version = ?",
        (str(fact_key), int(version)),
    ).fetchone()
    return _row(row)


def list_fact_records(fact_key: str) -> list[dict[str, Any]]:
    _ensure_schema()
    rows = get_connection().execute(
        "SELECT *, rowid AS record_rowid FROM world_fact_records "
        "WHERE fact_key = ? ORDER BY version ASC, record_rowid ASC",
        (str(fact_key),),
    ).fetchall()
    return [dict(row) for row in rows]


def list_latest_fact_records() -> list[dict[str, Any]]:
    _ensure_schema()
    rows = get_connection().execute(
        """
        SELECT r.*, r.rowid AS record_rowid
        FROM world_fact_records AS r
        JOIN (
            SELECT fact_key, MAX(version) AS max_version
            FROM world_fact_records GROUP BY fact_key
        ) AS m ON m.fact_key = r.fact_key AND m.max_version = r.version
        ORDER BY r.fact_key ASC
        """
    ).fetchall()
    return [dict(row) for row in rows]


def insert_fact_record(
    *,
    record_id: str,
    fact_key: str,
    version: int,
    kind: str,
    subject: str,
    scope_json: str,
    status: str,
    occurred_at: str | None,
    planned_at: str | None,
    recorded_at: str,
    source_type: str,
    source_ref: str | None,
    attributes_json: str,
    evidence_json: str,
    supersedes_record_id: str | None,
    relation: str,
) -> None:
    _ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            """
            INSERT INTO world_fact_records(
                record_id, fact_key, version, kind, subject, scope_json,
                status, occurred_at, planned_at, recorded_at, source_type,
                source_ref, attributes_json, evidence_json,
                supersedes_record_id, relation
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                fact_key,
                int(version),
                kind,
                subject,
                scope_json,
                status,
                occurred_at,
                planned_at,
                recorded_at,
                source_type,
                source_ref,
                attributes_json,
                evidence_json,
                supersedes_record_id,
                relation,
            ),
        )


# --- Public reports (append-only) -------------------------------------------


def get_fact_publication(publication_id: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT *, rowid AS publication_rowid FROM world_fact_publications "
        "WHERE publication_id = ?",
        (str(publication_id),),
    ).fetchone()
    return _row(row)


def get_fact_publication_for(record_id: str, relation: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT *, rowid AS publication_rowid FROM world_fact_publications "
        "WHERE fact_record_id = ? AND relation = ?",
        (str(record_id), str(relation)),
    ).fetchone()
    return _row(row)


def list_fact_publications(fact_key: str) -> list[dict[str, Any]]:
    _ensure_schema()
    rows = get_connection().execute(
        "SELECT *, rowid AS publication_rowid FROM world_fact_publications "
        "WHERE fact_key = ? ORDER BY disclosed_at ASC, publication_rowid ASC",
        (str(fact_key),),
    ).fetchall()
    return [dict(row) for row in rows]


def list_all_fact_publications() -> list[dict[str, Any]]:
    _ensure_schema()
    rows = get_connection().execute(
        "SELECT *, rowid AS publication_rowid FROM world_fact_publications "
        "ORDER BY disclosed_at ASC, publication_rowid ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def insert_fact_publication(
    *,
    publication_id: str,
    public_fact_id: str,
    fact_key: str,
    fact_record_id: str,
    fact_version: int,
    relation: str,
    disclosed_at: str,
    recorded_at: str,
    approved_by: str,
    news_card_id: str | None,
    news_variant_id: str | None,
    summary: str,
    market_reference_json: str,
    public_attributes_json: str,
) -> None:
    _ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            """
            INSERT INTO world_fact_publications(
                publication_id, public_fact_id, fact_key, fact_record_id,
                fact_version, relation, disclosed_at, recorded_at, approved_by,
                news_card_id, news_variant_id, summary,
                market_reference_json, public_attributes_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                publication_id,
                public_fact_id,
                fact_key,
                fact_record_id,
                int(fact_version),
                relation,
                disclosed_at,
                recorded_at,
                approved_by,
                news_card_id,
                news_variant_id,
                summary,
                market_reference_json,
                public_attributes_json,
            ),
        )


# --- Plot candidates (progress state; history is in events) -----------------


def list_plot_candidate_rows() -> list[dict[str, Any]]:
    _ensure_schema()
    rows = get_connection().execute(
        "SELECT * FROM world_plot_candidates ORDER BY recorded_at ASC, candidate_id ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def get_plot_candidate(candidate_id: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT * FROM world_plot_candidates WHERE candidate_id = ?",
        (str(candidate_id),),
    ).fetchone()
    return _row(row)


def get_plot_candidate_by_card(card_id: str) -> dict[str, Any] | None:
    _ensure_schema()
    row = get_connection().execute(
        "SELECT * FROM world_plot_candidates WHERE card_id = ?",
        (str(card_id),),
    ).fetchone()
    return _row(row)


def insert_plot_candidate(
    *,
    candidate_id: str,
    card_id: str,
    premises_json: str,
    on_premise_failure: str,
    defer_seconds: int | None,
    substitute_fact_key: str | None,
    deadline_at: str | None,
    outcome: str,
    reasons_json: str,
    recorded_at: str,
) -> None:
    _ensure_schema()
    conn = get_connection()
    with conn:
        conn.execute(
            """
            INSERT INTO world_plot_candidates(
                candidate_id, card_id, premises_json, on_premise_failure,
                defer_seconds, substitute_fact_key, deadline_at, outcome,
                reasons_json, defer_count, last_evaluated_at, recorded_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
            """,
            (
                candidate_id,
                card_id,
                premises_json,
                on_premise_failure,
                defer_seconds,
                substitute_fact_key,
                deadline_at,
                outcome,
                reasons_json,
                recorded_at,
                recorded_at,
            ),
        )


def update_plot_candidate_progress(
    *,
    candidate_id: str,
    outcome: str,
    reasons_json: str,
    last_evaluated_at: str,
    updated_at: str,
    defer_count: int | None = None,
) -> None:
    """Update progress columns only; fact/publication rows stay append-only."""
    _ensure_schema()
    conn = get_connection()
    with conn:
        if defer_count is None:
            conn.execute(
                "UPDATE world_plot_candidates SET outcome = ?, reasons_json = ?, "
                "last_evaluated_at = ?, updated_at = ? WHERE candidate_id = ?",
                (outcome, reasons_json, last_evaluated_at, updated_at, candidate_id),
            )
        else:
            conn.execute(
                "UPDATE world_plot_candidates SET outcome = ?, reasons_json = ?, "
                "last_evaluated_at = ?, updated_at = ?, defer_count = ? "
                "WHERE candidate_id = ?",
                (
                    outcome,
                    reasons_json,
                    last_evaluated_at,
                    updated_at,
                    int(defer_count),
                    candidate_id,
                ),
            )


def reschedule_pending_scenario_card(card_id: str, scheduled_at: str) -> bool:
    """Move a not-yet-decided scenario card to a later logical time (deferral).

    Only the scheduling timestamp of a pending candidate card is touched; no
    version, outcome or historical row is rewritten.  Returns ``False`` when the
    card was already claimed/suppressed/emitted and must not be moved.
    """
    _ensure_schema()
    conn = get_connection()
    with conn:
        cur = conn.execute(
            "UPDATE news SET scheduled_at = ? "
            "WHERE card_id = ? AND variant_id IS NULL AND is_suppressed = 0 "
            "AND activated_at IS NULL",
            (str(scheduled_at), str(card_id)),
        )
        return cur.rowcount > 0


def canonical_json(value: Any, *, name: str = "value") -> str:
    """Canonical JSON for semantic comparison/storage of JSON columns."""
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise WorldFactStoreError(f"{name} must be JSON-serializable") from exc


def parse_json_object(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def parse_json_list(raw: Any) -> list[Any]:
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def placeholders(values: Sequence[Any]) -> str:
    """Small helper so callers do not hand-build SQL placeholder lists."""
    return ",".join("?" for _ in values)

