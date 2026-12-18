"""Lightweight plot event instances and exclusive outcome groups.

Two additive progress tables live next to ``world_plot_candidates`` (they do
not change that table, so old rooms keep working):

* ``world_plot_instances`` -- one row per occurrence of a recurring authored
  event (for example ``world-war#1`` and ``world-war#2``).  An instance names
  its template, participants, the previous instance it follows (``aftermath_of``)
  and the authoritative fact keys for its occurrence/aftermath.  Instances are
  independent: a second world war is a new row with its own candidate/card and
  is never blocked by a global "already happened" flag.
* ``world_plot_exclusive_groups`` -- optional mutually exclusive choice group
  for candidates.  Only the first candidate that succeeds wins; siblings are
  cancelled with ``EXCLUSIVE_GROUP_SELECTED`` and recorded.  A failed/suppressed
  sibling does not lock the group.

All functions assume the caller already entered the room database context.
Writes join the caller's transaction (``with conn`` is transaction-aware in
``infra.sqlite.db``); read paths never create tables.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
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


class WorldPlotInstanceError(ValueError):
    """Invalid plot instance / exclusive group input or a replay conflict."""


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS world_plot_instances (
    instance_id TEXT PRIMARY KEY,
    template_key TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    participants_json TEXT NOT NULL DEFAULT '[]',
    aftermath_of_instance_id TEXT,
    occurred_fact_key TEXT,
    aftermath_fact_key TEXT,
    card_id TEXT,
    candidate_id TEXT,
    status TEXT NOT NULL DEFAULT 'PLANNED'
        CHECK (status IN ('PLANNED', 'ACTIVE', 'OCCURRED', 'FAILED', 'CANCELLED', 'SUBSTITUTED', 'SUPPRESSED')),
    attributes_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(template_key, sequence)
);
CREATE INDEX IF NOT EXISTS world_plot_instances_template
    ON world_plot_instances(template_key, sequence);
CREATE INDEX IF NOT EXISTS world_plot_instances_aftermath
    ON world_plot_instances(aftermath_of_instance_id);
CREATE INDEX IF NOT EXISTS world_plot_instances_candidate
    ON world_plot_instances(candidate_id);

CREATE TABLE IF NOT EXISTS world_plot_exclusive_groups (
    candidate_id TEXT PRIMARY KEY,
    group_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS world_plot_exclusive_groups_key
    ON world_plot_exclusive_groups(group_key);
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

INSTANCE_SPEC_KEYS = frozenset(
    {
        "template_key",
        "instance_id",
        "participants",
        "aftermath_of",
        "occurred_fact_key",
        "aftermath_fact_key",
        "attributes",
    }
)
INSTANCE_STATUSES = (
    "PLANNED",
    "ACTIVE",
    "OCCURRED",
    "FAILED",
    "CANCELLED",
    "SUBSTITUTED",
    "SUPPRESSED",
)


def _schema_state(conn: Any) -> tuple[list[str], list[str]]:
    return missing_objects(conn, _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES)


def ensure_schema(*, readonly: bool = False, force: bool = False) -> None:
    """Create/verify the additive tables without committing a caller transaction."""
    conn = get_connection()
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                "world_plot_instances",
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="init_world_plot_instances_schema()",
                readonly=True,
            )
        return
    if not force and _READY_CACHE.contains(conn):
        return
    missing_tables, missing_indexes = _schema_state(conn)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "world_plot_instances",
                missing_tables,
                in_transaction=True,
                migration="init_world_plot_instances_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = _schema_state(conn)
    if missing_indexes:
        execute_optional_indexes(conn, _INDEX_STATEMENTS, missing_indexes)
    missing_tables, missing_indexes = _schema_state(conn)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def init_world_plot_instances_schema() -> None:
    ensure_schema(force=True)


def _prepare_read() -> None:
    conn = get_connection()
    if _READY_CACHE.contains(conn):
        return
    ensure_schema(readonly=True)


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _json_list(raw: Any) -> list[Any]:
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _json_obj(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _canonical(value: Any, *, name: str) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise WorldPlotInstanceError(f"{name} must be JSON-serializable") from exc


def normalize_instance_spec(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize an author/host ``instance`` mapping."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise WorldPlotInstanceError("instance must be a mapping")
    unknown = set(raw.keys()) - INSTANCE_SPEC_KEYS
    if unknown:
        raise WorldPlotInstanceError(f"unknown instance field(s): {sorted(unknown)}")

    def _text(name: str, *, required: bool = False) -> str | None:
        value = raw.get(name)
        if value is None:
            if required:
                raise WorldPlotInstanceError(f"instance.{name} is required")
            return None
        if not isinstance(value, str) or not value.strip():
            raise WorldPlotInstanceError(f"instance.{name} must be a non-empty string")
        text = value.strip()
        if len(text) > 200:
            raise WorldPlotInstanceError(f"instance.{name} is too long")
        return text

    template_key = _text("template_key", required=True)
    instance_id = _text("instance_id")
    aftermath_of = _text("aftermath_of")
    occurred_fact_key = _text("occurred_fact_key")
    aftermath_fact_key = _text("aftermath_fact_key")
    if instance_id is not None and aftermath_of == instance_id:
        raise WorldPlotInstanceError("instance.aftermath_of cannot reference itself")

    participants_raw = raw.get("participants")
    participants: list[str] = []
    if participants_raw is not None:
        if isinstance(participants_raw, (str, bytes)) or not isinstance(
            participants_raw, Sequence
        ):
            raise WorldPlotInstanceError("instance.participants must be a sequence of strings")
        for item in participants_raw:
            if not isinstance(item, str) or not item.strip():
                raise WorldPlotInstanceError("instance.participants must contain non-empty strings")
            if item.strip() not in participants:
                participants.append(item.strip())

    attributes_raw = raw.get("attributes")
    if attributes_raw is not None and not isinstance(attributes_raw, Mapping):
        raise WorldPlotInstanceError("instance.attributes must be a mapping")
    attributes = dict(attributes_raw or {})

    spec: dict[str, Any] = {
        "template_key": template_key,
        "instance_id": instance_id,
        "participants": participants,
        "aftermath_of": aftermath_of,
        "occurred_fact_key": occurred_fact_key,
        "aftermath_fact_key": aftermath_fact_key,
        "attributes": attributes,
    }
    # Validate JSON round-trip early.
    _canonical(participants, name="participants")
    _canonical(attributes, name="attributes")
    return spec


def _semantics(spec: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        str(spec.get("template_key") or ""),
        tuple(spec.get("participants") or []),
        spec.get("aftermath_of"),
        spec.get("occurred_fact_key"),
        spec.get("aftermath_fact_key"),
        _canonical(dict(spec.get("attributes") or {}), name="attributes"),
    )


def _instance_row_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "instance_id": row["instance_id"],
        "template_key": row["template_key"],
        "sequence": int(row["sequence"]),
        "participants": _json_list(row["participants_json"]),
        "aftermath_of": row["aftermath_of_instance_id"],
        "occurred_fact_key": row["occurred_fact_key"],
        "aftermath_fact_key": row["aftermath_fact_key"],
        "card_id": row["card_id"],
        "candidate_id": row["candidate_id"],
        "status": row["status"],
        "attributes": _json_obj(row["attributes_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_instance(instance_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        "SELECT * FROM world_plot_instances WHERE instance_id = ?", (str(instance_id),)
    ).fetchone()
    return _instance_row_dict(row) if row is not None else None


def get_instance_by_candidate(candidate_id: str) -> dict[str, Any] | None:
    _prepare_read()
    row = get_connection().execute(
        "SELECT * FROM world_plot_instances WHERE candidate_id = ?", (str(candidate_id),)
    ).fetchone()
    return _instance_row_dict(row) if row is not None else None


def list_instances(*, template_key: str | None = None) -> list[dict[str, Any]]:
    _prepare_read()
    conn = get_connection()
    if template_key is not None:
        rows = conn.execute(
            "SELECT * FROM world_plot_instances WHERE template_key = ? "
            "ORDER BY template_key ASC, sequence ASC",
            (str(template_key),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM world_plot_instances ORDER BY template_key ASC, sequence ASC"
        ).fetchall()
    return [_instance_row_dict(row) for row in rows]


def allocate_instance(
    *,
    spec: Mapping[str, Any],
    card_id: str,
    candidate_id: str,
    now_iso: str,
) -> dict[str, Any]:
    """Create or verify one instance inside the caller's write transaction.

    Explicit ``instance_id`` is idempotent when the semantics match and is
    rejected when the id already belongs to different semantics/candidate.
    Omitted ``instance_id`` allocates the next ``{template_key}#{sequence}``;
    a retry for the same candidate reuses that candidate's existing instance.
    """
    ensure_schema()
    conn = get_connection()
    normalized = normalize_instance_spec(spec)
    if normalized is None:
        raise WorldPlotInstanceError("instance spec is required")
    explicit_id = normalized["instance_id"]

    existing = get_instance_by_candidate(str(candidate_id))
    if existing is not None:
        if existing["template_key"] != normalized["template_key"] or _semantics(
            {**existing, "instance_id": explicit_id}
        ) != _semantics(normalized):
            raise WorldPlotInstanceError(
                "candidate already owns an instance with different semantics"
            )
        return existing

    if explicit_id is not None:
        existing = get_instance(explicit_id)
        if existing is not None:
            if _semantics(existing) != _semantics(normalized):
                raise WorldPlotInstanceError(
                    "instance_id already exists with different semantics"
                )
            if existing["candidate_id"] not in (None, "", str(candidate_id)):
                raise WorldPlotInstanceError(
                    "instance_id already belongs to another candidate"
                )
            if existing["card_id"] not in (None, "", str(card_id)):
                raise WorldPlotInstanceError("instance_id already belongs to another card")
            conn.execute(
                "UPDATE world_plot_instances SET candidate_id = ?, card_id = ?, updated_at = ? "
                "WHERE instance_id = ?",
                (str(candidate_id), str(card_id), now_iso, explicit_id),
            )
            existing.update(
                candidate_id=str(candidate_id), card_id=str(card_id), updated_at=now_iso
            )
            return existing
        aftermath_of = normalized["aftermath_of"]
        instance_id = explicit_id
        sequence = _next_sequence(conn, normalized["template_key"], preferred=instance_id)
    else:
        aftermath_of = normalized["aftermath_of"]
        # Idempotent retry with the same semantics but no explicit id: reuse an
        # unlinked or same-card instance that matches.
        for row in conn.execute(
            "SELECT * FROM world_plot_instances WHERE template_key = ? ORDER BY sequence ASC",
            (normalized["template_key"],),
        ).fetchall():
            candidate = _instance_row_dict(row)
            if candidate["candidate_id"] in (None, "", str(candidate_id)) and _semantics(
                candidate
            ) == _semantics(normalized):
                aftermath_of = candidate["aftermath_of"]
                isinstance_id = candidate["instance_id"]
                if candidate["candidate_id"] in (None, ""):
                    conn.execute(
                        "UPDATE world_plot_instances SET candidate_id = ?, card_id = ?, "
                        "updated_at = ? WHERE instance_id = ?",
                        (str(candidate_id), str(card_id), now_iso, isinstance_id),
                    )
                    candidate.update(
                        candidate_id=str(candidate_id),
                        card_id=str(card_id),
                        updated_at=now_iso,
                    )
                return candidate
        sequence = _next_sequence(conn, normalized["template_key"])
        instance_id = f"{normalized['template_key']}#{sequence}"
        if aftermath_of is not None and aftermath_of == instance_id:
            raise WorldPlotInstanceError("instance.aftermath_of cannot reference itself")

    if aftermath_of is not None and get_instance(aftermath_of) is None:
        raise WorldPlotInstanceError(
            f"instance.aftermath_of references unknown instance {aftermath_of!r}"
        )
    if aftermath_of == instance_id:
        raise WorldPlotInstanceError("instance.aftermath_of cannot reference itself")

    conn.execute(
        "INSERT INTO world_plot_instances("
        "instance_id, template_key, sequence, participants_json, aftermath_of_instance_id, "
        "occurred_fact_key, aftermath_fact_key, card_id, candidate_id, status, "
        "attributes_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PLANNED', ?, ?, ?)",
        (
            instance_id,
            normalized["template_key"],
            int(sequence),
            _canonical(normalized["participants"], name="participants"),
            aftermath_of,
            normalized["occurred_fact_key"],
            normalized["aftermath_fact_key"],
            str(card_id),
            str(candidate_id),
            _canonical(normalized["attributes"], name="attributes"),
            now_iso,
            now_iso,
        ),
    )
    row = conn.execute(
        "SELECT * FROM world_plot_instances WHERE instance_id = ?", (instance_id,)
    ).fetchone()
    return _instance_row_dict(row)


def _next_sequence(conn: Any, template_key: str, *, preferred: str | None = None) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) AS max_seq FROM world_plot_instances "
        "WHERE template_key = ?",
        (str(template_key),),
    ).fetchone()
    next_seq = int(row["max_seq"] or 0) + 1
    if preferred and "#" in preferred:
        try:
            hinted = int(preferred.rsplit("#", 1)[1])
        except ValueError:
            hinted = 0
        if hinted > 0 and hinted not in {
            int(r["sequence"])
            for r in conn.execute(
                "SELECT sequence FROM world_plot_instances WHERE template_key = ?",
                (str(template_key),),
            ).fetchall()
        }:
            next_seq = max(next_seq, hinted)
    return next_seq


def update_instance_status_by_candidate(
    candidate_id: str, status: str, *, updated_at: str | None = None
) -> None:
    """Best-effort status mirror of a candidate outcome onto its instance row."""
    if status not in INSTANCE_STATUSES:
        return
    try:
        ensure_schema()
        conn = get_connection()
        conn.execute(
            "UPDATE world_plot_instances SET status = ?, updated_at = COALESCE(?, updated_at) "
            "WHERE candidate_id = ?",
            (status, updated_at, str(candidate_id)),
        )
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return


# --- Exclusive outcome groups -------------------------------------------------


def get_group(candidate_id: str) -> str | None:
    try:
        _prepare_read()
        row = get_connection().execute(
            "SELECT group_key FROM world_plot_exclusive_groups WHERE candidate_id = ?",
            (str(candidate_id),),
        ).fetchone()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return None
    return str(row["group_key"]) if row is not None else None


def list_group_members(group_key: str) -> list[str]:
    try:
        _prepare_read()
        rows = get_connection().execute(
            "SELECT candidate_id FROM world_plot_exclusive_groups WHERE group_key = ? "
            "ORDER BY rowid ASC",
            (str(group_key),),
        ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return []
    return [str(row["candidate_id"]) for row in rows]


def list_groups() -> dict[str, list[str]]:
    try:
        _prepare_read()
        rows = get_connection().execute(
            "SELECT candidate_id, group_key FROM world_plot_exclusive_groups "
            "ORDER BY rowid ASC"
        ).fetchall()
    except (sqlite3.OperationalError, SchemaNotInitializedError):
        return {}
    groups: dict[str, list[str]] = {}
    for row in rows:
        groups.setdefault(str(row["group_key"]), []).append(str(row["candidate_id"]))
    return groups


def insert_group(*, candidate_id: str, group_key: str, created_at: str) -> None:
    ensure_schema()
    conn = get_connection()
    row = conn.execute(
        "SELECT group_key FROM world_plot_exclusive_groups WHERE candidate_id = ?",
        (str(candidate_id),),
    ).fetchone()
    if row is not None:
        if str(row["group_key"]) != str(group_key):
            raise WorldPlotInstanceError(
                "candidate already belongs to a different exclusive group"
            )
        return
    conn.execute(
        "INSERT INTO world_plot_exclusive_groups(candidate_id, group_key, created_at) "
        "VALUES (?, ?, ?)",
        (str(candidate_id), str(group_key), created_at),
    )
