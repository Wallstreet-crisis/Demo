"""Room-local player claim records for passwordless local sessions.

Tokens themselves are stateless HMAC-signed values.  The claim table only
records that an account has been claimed in a room once, so a second client
cannot silently take over an existing player identity.
"""
from __future__ import annotations

from datetime import datetime, timezone

from ifrontier.infra.sqlite.db import get_connection


def init_auth_schema() -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auth_claims (
                actor_id TEXT PRIMARY KEY,
                claimed_at TEXT NOT NULL
            )
            """
        )


def get_claim(actor_id: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM auth_claims WHERE actor_id = ?",
        (str(actor_id),),
    ).fetchone()
    return dict(row) if row else None


def try_insert_claim(actor_id: str) -> bool:
    """Insert the first claim; return False if another claim won the race."""
    conn = get_connection()
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO auth_claims(actor_id, claimed_at) VALUES (?, ?)",
            (str(actor_id), datetime.now(timezone.utc).isoformat()),
        )
    return cur.rowcount > 0
