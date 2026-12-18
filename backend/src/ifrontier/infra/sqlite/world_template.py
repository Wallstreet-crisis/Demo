"""SQLite storage for versioned world templates, authoring scenarios and room
snapshots.

Two independent schemas live here:

* **Global studio database** (``IF_GLOBAL_STUDIO_DB``) -- authoring side:
  draft/published template versions, scenario imports, local-id mapping,
  relative schedules and arbitrary metadata/extension blobs.
* **Room database** (``data/rooms/<room>/ledger.db``) -- runtime side:
  one immutable world-template snapshot per room plus the prewritten text
  candidates.  Prewritten candidates are intentionally stored *outside* the
  ``news`` table so that runtime predicates such as ``has_variant`` and
  ``list_pending_scenario_cards`` only ever observe performed runtime versions.

The tables are additive and created with ``CREATE TABLE IF NOT EXISTS``.  No
existing table is altered.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional


WORLD_SCHEMA_VERSION = 1

#: Explicit news columns written by world-template instantiation/import.  Using
#: one shared list here prevents the authoring import and the room snapshot
#: instantiation from drifting apart on column coverage.
NEWS_COLUMNS = (
    "card_id",
    "variant_id",
    "kind",
    "text",
    "symbols_json",
    "tags_json",
    "publisher_id",
    "published_at",
    "is_suppressed",
    "suppression_reason",
    "truth_payload_json",
    "image_uri",
    "image_anchor_id",
    "preset_id",
    "rarity",
    "faction",
    "created_at",
    "author_id",
    "parent_variant_id",
    "mutation_depth",
    "influence_cost",
    "risk_roll_json",
    "parent_card_id",
    "activation_prob",
    "scheduled_at",
    "success_criteria_json",
    "failure_outcome_json",
    "scenario_id",
    "activated_at",
    "scenario_outcome",
)

_NEWS_JSON_COLUMNS = {
    "symbols_json",
    "tags_json",
    "truth_payload_json",
    "risk_roll_json",
    "success_criteria_json",
    "failure_outcome_json",
}


def insert_news_row(conn: sqlite3.Connection, values: dict[str, Any]) -> None:
    """Insert one ``news`` row from a field dictionary.

    JSON columns accept either pre-serialized strings or Python values.  The
    caller owns the transaction (this helper never commits).
    """

    cols = ", ".join(NEWS_COLUMNS)
    marks = ", ".join("?" for _ in NEWS_COLUMNS)
    payload: list[Any] = []
    for col in NEWS_COLUMNS:
        value = values.get(col)
        if col in _NEWS_JSON_COLUMNS:
            if isinstance(value, str):
                payload.append(value)
            else:
                if value is None:
                    value = [] if col in {"symbols_json", "tags_json"} else {}
                payload.append(json.dumps(value, ensure_ascii=False))
        elif col == "is_suppressed":
            payload.append(1 if value else 0)
        else:
            payload.append(value)
    conn.execute(f"INSERT INTO news ({cols}) VALUES ({marks})", tuple(payload))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def parse_json(raw: Any, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def json_obj(raw: Any, default: Any = None) -> Any:
    """Parse a JSON column; return ``default`` for null/empty/malformed values."""

    value = parse_json(raw, default)
    return default if value is None else value


def get_global_studio_db_path(db_path: str | os.PathLike[str] | None = None) -> Path:
    raw = str(db_path) if db_path is not None else os.getenv("IF_GLOBAL_STUDIO_DB", "global_studio.db")
    path = Path(raw or "global_studio.db")
    if path.parent and str(path.parent) not in {"", "."}:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


def init_world_template_global_schema(conn: sqlite3.Connection) -> None:
    """Create additive authoring tables in the global studio database."""

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS world_templates (
            template_id TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            draft_json TEXT,
            draft_hash TEXT,
            draft_updated_at TEXT,
            current_version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS world_template_versions (
            template_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            package_json TEXT NOT NULL,
            package_hash TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            actor_id TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY (template_id, version)
        );

        CREATE TABLE IF NOT EXISTS world_scenario_templates (
            scenario_id TEXT PRIMARY KEY,
            template_id TEXT,
            template_version INTEGER,
            template_json TEXT NOT NULL DEFAULT '{}',
            package_hash TEXT NOT NULL DEFAULT '',
            export_format_version INTEGER NOT NULL DEFAULT 2,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            extension_json TEXT NOT NULL DEFAULT '{}',
            source TEXT NOT NULL DEFAULT 'import',
            actor_id TEXT,
            imported_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS world_scenario_ref_map (
            scenario_id TEXT NOT NULL,
            entity_kind TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT '',
            local_id TEXT NOT NULL,
            instance_id TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (scenario_id, entity_kind, scope, local_id)
        );
        CREATE INDEX IF NOT EXISTS idx_world_ref_instance
            ON world_scenario_ref_map(scenario_id, entity_kind, instance_id);

        CREATE TABLE IF NOT EXISTS world_scenario_card_schedules (
            scenario_id TEXT NOT NULL,
            card_id TEXT NOT NULL,
            schedule_json TEXT NOT NULL,
            preview_scheduled_at TEXT,
            PRIMARY KEY (scenario_id, card_id)
        );

        CREATE TABLE IF NOT EXISTS world_scenario_metadata (
            scenario_id TEXT NOT NULL,
            entity_kind TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (scenario_id, entity_kind, entity_id)
        );
        """
    )
    conn.commit()


def init_world_template_room_schema(conn: sqlite3.Connection) -> None:
    """Create additive runtime tables in one room database."""

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS room_world_template_snapshot (
            room_id TEXT PRIMARY KEY,
            snapshot_version INTEGER NOT NULL DEFAULT 1,
            template_id TEXT,
            template_version INTEGER,
            source_scenario_id TEXT,
            package_hash TEXT NOT NULL DEFAULT '',
            time_base_json TEXT NOT NULL DEFAULT '{}',
            snapshot_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        -- Author-prewritten text candidates.  Runtime variants continue to live
        -- in the ``news`` table with a non-null ``variant_id``; rows here are
        -- never counted as performed versions.
        CREATE TABLE IF NOT EXISTS world_card_variants (
            card_id TEXT NOT NULL,
            variant_id TEXT NOT NULL,
            parent_variant_id TEXT,
            scenario_id TEXT,
            phase TEXT NOT NULL DEFAULT 'prewritten',
            source TEXT NOT NULL DEFAULT 'template',
            kind TEXT,
            text TEXT NOT NULL DEFAULT '',
            author_id TEXT,
            mutation_depth INTEGER NOT NULL DEFAULT 0,
            influence_cost REAL NOT NULL DEFAULT 0.0,
            risk_roll_json TEXT NOT NULL DEFAULT '{}',
            symbols_json TEXT NOT NULL DEFAULT '[]',
            tags_json TEXT NOT NULL DEFAULT '[]',
            truth_payload_json TEXT NOT NULL DEFAULT '{}',
            image_uri TEXT,
            image_anchor_id TEXT,
            rarity TEXT,
            faction TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            extensions_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            PRIMARY KEY (card_id, variant_id)
        );
        CREATE INDEX IF NOT EXISTS idx_world_card_variants_card
            ON world_card_variants(card_id);
        """
    )
    conn.commit()


def open_global_world_conn(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open the global studio database and make sure both schemas exist.

    ``news``/``news_scenario_meta`` are created as well so the service can be
    used before the legacy API has touched the database.
    """

    path = get_global_studio_db_path(db_path)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        from ifrontier.infra.sqlite.news import init_news_schema

        init_news_schema(conn)
    except Exception:
        # An already-initialised global database must remain usable even if the
        # legacy table is missing for a new test database; callers will report a
        # readable error when they try to read/write scenario rows.
        conn.rollback()
    init_world_template_global_schema(conn)
    return conn


@contextmanager
def global_connection(conn: Optional[sqlite3.Connection] = None) -> Iterator[sqlite3.Connection]:
    """Yield a schema-ensured global studio connection.

    An explicitly passed connection is reused and left open (its transaction
    owner keeps commit/rollback responsibility); a connection opened here is
    closed afterwards.
    """

    if conn is not None:
        if getattr(conn, "row_factory", None) is None:
            conn.row_factory = sqlite3.Row
        init_world_template_global_schema(conn)
        yield conn
        return
    opened = open_global_world_conn()
    try:
        yield opened
    finally:
        try:
            opened.close()
        except Exception:
            pass


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block in one ``BEGIN IMMEDIATE`` transaction.

    If the caller already opened a transaction (for example the global studio
    connection shared by the legacy API), the block joins it and leaves
    commit/rollback to its owner.
    """

    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (str(table),),
    ).fetchone()
    return row is not None


__all__ = [
    "WORLD_SCHEMA_VERSION",
    "get_global_studio_db_path",
    "global_connection",
    "init_world_template_global_schema",
    "init_world_template_room_schema",
    "immediate_transaction",
    "json_obj",
    "json_dumps",
    "open_global_world_conn",
    "parse_json",
    "table_exists",
    "utc_now_iso",
]
