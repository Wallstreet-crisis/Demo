"""Room-local transferable rights (first use: a backup shipping slot)."""
from __future__ import annotations

from typing import Any

from ifrontier.infra.sqlite.db import get_connection


def init_rights_schema() -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS rights (
                credential_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                issuer_id TEXT NOT NULL,
                holder_id TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                expires_at TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                locked_by TEXT,
                lock_expires_at TEXT,
                used_at TEXT,
                used_by TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS right_events (
                event_id TEXT PRIMARY KEY,
                credential_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                from_holder TEXT,
                to_holder TEXT,
                holder_id TEXT,
                version INTEGER NOT NULL,
                occurred_at TEXT NOT NULL,
                actor_id TEXT,
                payload_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS right_events_credential "
            "ON right_events(credential_id, version)"
        )


def get_right_row(credential_id: str) -> dict[str, Any] | None:
    row = get_connection().execute(
        "SELECT * FROM rights WHERE credential_id = ?", (str(credential_id),)
    ).fetchone()
    return dict(row) if row else None


def get_right_event(event_id: str) -> dict[str, Any] | None:
    row = get_connection().execute(
        "SELECT * FROM right_events WHERE event_id = ?", (str(event_id),)
    ).fetchone()
    return dict(row) if row else None


def insert_right_event(
    *,
    event_id: str,
    credential_id: str,
    event_type: str,
    version: int,
    occurred_at: str,
    actor_id: str | None = None,
    from_holder: str | None = None,
    to_holder: str | None = None,
    holder_id: str | None = None,
    payload_json: str = "{}",
) -> None:
    get_connection().execute(
        """
        INSERT INTO right_events(
            event_id, credential_id, event_type, from_holder, to_holder,
            holder_id, version, occurred_at, actor_id, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            credential_id,
            event_type,
            from_holder,
            to_holder,
            holder_id,
            int(version),
            occurred_at,
            actor_id,
            payload_json,
        ),
    )


def list_right_events(credential_id: str) -> list[dict[str, Any]]:
    rows = get_connection().execute(
        "SELECT * FROM right_events WHERE credential_id = ? ORDER BY rowid ASC",
        (str(credential_id),),
    ).fetchall()
    return [dict(row) for row in rows]
