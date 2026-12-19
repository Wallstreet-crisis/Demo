"""Persistence for the room-clock driven news/time task queue.

One additive table ``news_time_tasks`` lives in each room database.  Every row
is one *planned* piece of work (a delayed bot reaction, a propagation hop, a
promotion batch, ...) with a stable ``dedupe_key``, a room-clock ``due_at`` and
an optional action/business deadline ``expires_at``.

Design rules (设计/27 §2/§3.1):

* No wall clock is read here.  Every timestamp is supplied by the caller as a
  room-clock value and normalised to UTC ISO-8601 (``+00:00``) so SQL string
  comparisons are chronologically valid.
* ``enqueue_task`` is idempotent: the unique ``dedupe_key`` returns the
  existing row (``created=False``) and terminal rows are never resurrected.
* State transitions are explicit and guarded (``PENDING``/``CLAIMED`` ->
  ``DONE``/``FAILED``/``CANCELLED``/``EXPIRED``); a stale ``CLAIMED`` row left
  behind by a crash can be reclaimed after its lease expires.
* Writes use the transaction-aware connection, so callers may enqueue inside
  an outer ``transaction()`` (the write joins that transaction).  ``ensure_schema``
  creates the table lazily on first use; Lead also registers
  ``init_news_time_schema`` in the room/schema initialisation path.
"""
from __future__ import annotations

import json
import sqlite3
import weakref
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection

STATUSES = ("PENDING", "CLAIMED", "DONE", "FAILED", "CANCELLED", "EXPIRED")
ACTIVE_STATUSES = ("PENDING", "CLAIMED")
TERMINAL_STATUSES = ("DONE", "FAILED", "CANCELLED", "EXPIRED")

_TABLE_STATEMENTS = [
    "CREATE TABLE IF NOT EXISTS news_time_tasks ("
    "task_id TEXT PRIMARY KEY, "
    "dedupe_key TEXT NOT NULL UNIQUE, "
    "kind TEXT NOT NULL, "
    "status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','CLAIMED','DONE','FAILED','CANCELLED','EXPIRED')), "
    "due_at TEXT NOT NULL, expires_at TEXT, variant_id TEXT, card_id TEXT, source_group TEXT, "
    "actor_id TEXT, target_id TEXT, cohort_id TEXT, correlation_id TEXT, "
    "payload_json TEXT NOT NULL DEFAULT '{}', result_json TEXT NOT NULL DEFAULT '{}', "
    "attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3, "
    "claimed_at TEXT, completed_at TEXT, last_error TEXT, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
]
_INDEX_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS news_time_tasks_status_due ON news_time_tasks(status, due_at)",
    "CREATE INDEX IF NOT EXISTS news_time_tasks_kind_status_due ON news_time_tasks(kind, status, due_at)",
    "CREATE INDEX IF NOT EXISTS news_time_tasks_variant ON news_time_tasks(variant_id)",
    "CREATE INDEX IF NOT EXISTS news_time_tasks_source_group ON news_time_tasks(source_group)",
    "CREATE INDEX IF NOT EXISTS news_time_tasks_status_expires ON news_time_tasks(status, expires_at)",
]

# Per-connection "schema already ensured" cache so hot write paths skip DDL.
# Weak values are dropped automatically when a room/thread connection closes.
_READY_CONNECTIONS: "weakref.WeakSet[Any]" = weakref.WeakSet()


# ---------------------------------------------------------------------------
# Time helpers (no wall clock)
# ---------------------------------------------------------------------------

def parse_utc(value: Any, *, name: str = "timestamp") -> datetime:
    """Parse an ISO string / datetime and normalise it to UTC."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"invalid {name}") from exc
    else:
        raise ValueError(f"invalid {name}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_utc(value: Any, *, name: str = "timestamp") -> str:
    """Canonical UTC ISO-8601 text used for every stored/compared timestamp."""
    return parse_utc(value, name=name).isoformat()


def _as_iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return iso_utc(value)


def _json_text(value: Any) -> str:
    if value is None:
        return "{}"
    if isinstance(value, str):
        return value
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _table_exists(conn: Any) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_time_tasks'"
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def ensure_schema(*, force: bool = False) -> None:
    """Create the additive table/indexes if missing (idempotent)."""
    conn = get_connection()
    if not force:
        try:
            if conn in _READY_CONNECTIONS:
                return
        except TypeError:
            pass
    try:
        with conn:
            for stmt in _TABLE_STATEMENTS:
                conn.execute(stmt)
            for stmt in _INDEX_STATEMENTS:
                conn.execute(stmt)
    except sqlite3.OperationalError:
        # A concurrent initialiser may have created the objects; re-check.
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='news_time_tasks'"
        ).fetchone()
        if row is None:
            raise
    try:
        _READY_CONNECTIONS.add(conn)
    except TypeError:
        pass


def init_news_time_schema() -> None:
    ensure_schema(force=True)


# ---------------------------------------------------------------------------
# Enqueue / read
# ---------------------------------------------------------------------------

def enqueue_task(
    *,
    kind: str,
    dedupe_key: str,
    due_at: Any,
    now: Any,
    expires_at: Any = None,
    variant_id: str | None = None,
    card_id: str | None = None,
    source_group: str | None = None,
    actor_id: str | None = None,
    target_id: str | None = None,
    cohort_id: str | None = None,
    correlation_id: str | None = None,
    payload: Mapping[str, Any] | str | None = None,
    max_attempts: int = 3,
    task_id: str | None = None,
    status: str = "PENDING",
) -> tuple[dict[str, Any], bool]:
    """Insert one task unless its ``dedupe_key`` already exists.

    Returns ``(row, created)``.  An existing row is returned untouched even if
    it is already terminal, so a replayed exposure can never resurrect work.
    """
    kind_s = str(kind or "").strip()
    key_s = str(dedupe_key or "").strip()
    if not kind_s:
        raise ValueError("kind is required")
    if not key_s:
        raise ValueError("dedupe_key is required")
    if status not in STATUSES:
        raise ValueError(f"invalid status {status!r}")
    ensure_schema()
    conn = get_connection()
    now_iso = iso_utc(now, name="now")
    due_iso = iso_utc(due_at, name="due_at")
    with conn:
        existing = conn.execute(
            "SELECT * FROM news_time_tasks WHERE dedupe_key = ?", (key_s,)
        ).fetchone()
        if existing is not None:
            return dict(existing), False
        new_id = str(task_id or uuid4())
        try:
            conn.execute(
                """
                INSERT INTO news_time_tasks (
                    task_id, dedupe_key, kind, status, due_at, expires_at,
                    variant_id, card_id, source_group, actor_id, target_id,
                    cohort_id, correlation_id, payload_json, result_json,
                    attempts, max_attempts, claimed_at, completed_at, last_error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 0, ?, NULL, NULL, NULL, ?, ?)
                """,
                (
                    new_id,
                    key_s,
                    kind_s,
                    status,
                    due_iso,
                    _as_iso(expires_at),
                    variant_id,
                    card_id,
                    source_group,
                    actor_id,
                    target_id,
                    cohort_id,
                    correlation_id,
                    _json_text(payload),
                    int(max_attempts),
                    now_iso,
                    now_iso,
                ),
            )
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT * FROM news_time_tasks WHERE dedupe_key = ?", (key_s,)
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            raise
    row = conn.execute(
        "SELECT * FROM news_time_tasks WHERE task_id = ?", (new_id,)
    ).fetchone()
    return dict(row), True


def get_task(task_id: str) -> dict[str, Any] | None:
    conn = get_connection()
    if not _table_exists(conn):
        return None
    row = conn.execute(
        "SELECT * FROM news_time_tasks WHERE task_id = ?", (str(task_id),)
    ).fetchone()
    return dict(row) if row is not None else None


def get_task_by_dedupe(dedupe_key: str) -> dict[str, Any] | None:
    conn = get_connection()
    if not _table_exists(conn):
        return None
    row = conn.execute(
        "SELECT * FROM news_time_tasks WHERE dedupe_key = ?", (str(dedupe_key),)
    ).fetchone()
    return dict(row) if row is not None else None


def list_tasks(
    *,
    status: str | Iterable[str] | None = None,
    kind: str | Iterable[str] | None = None,
    variant_id: str | None = None,
    source_group: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    conn = get_connection()
    if not _table_exists(conn):
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        values = [status] if isinstance(status, str) else list(status)
        clauses.append("status IN (" + ",".join("?" for _ in values) + ")")
        params.extend(values)
    if kind:
        values = [kind] if isinstance(kind, str) else list(kind)
        clauses.append("kind IN (" + ",".join("?" for _ in values) + ")")
        params.extend(values)
    if variant_id is not None:
        clauses.append("variant_id = ?")
        params.append(str(variant_id))
    if source_group is not None:
        clauses.append("source_group = ?")
        params.append(str(source_group))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT * FROM news_time_tasks{where} ORDER BY due_at ASC, rowid ASC "
        "LIMIT ? OFFSET ?"
    )
    params.extend([max(1, int(limit)), max(0, int(offset))])
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


def list_due_tasks(
    now: Any,
    *,
    limit: int = 64,
    kinds: Iterable[str] | None = None,
    stale_before: Any = None,
) -> list[dict[str, Any]]:
    """Return due work in stable ``(due_at, rowid)`` order.

    Includes ``PENDING`` rows whose ``due_at <= now`` and, when
    ``stale_before`` is supplied, ``CLAIMED`` rows whose lease is older than
    that cutoff (crash recovery).
    """
    conn = get_connection()
    if not _table_exists(conn):
        return []
    now_iso = iso_utc(now, name="now")
    clauses: list[str] = []
    params: list[Any] = []
    if stale_before is None:
        clauses.append("(status = 'PENDING' AND due_at <= ?)")
        params.append(now_iso)
    else:
        stale_iso = iso_utc(stale_before, name="stale_before")
        clauses.append(
            "((status = 'PENDING' AND due_at <= ?) OR "
            "(status = 'CLAIMED' AND due_at <= ? AND (claimed_at IS NULL OR claimed_at <= ?)))"
        )
        params.extend([now_iso, now_iso, stale_iso])
    if kinds:
        values = [str(k) for k in kinds]
        clauses.append("kind IN (" + ",".join("?" for _ in values) + ")")
        params.extend(values)
    sql = (
        "SELECT * FROM news_time_tasks WHERE "
        + " AND ".join(clauses)
        + " ORDER BY due_at ASC, rowid ASC LIMIT ?"
    )
    params.append(max(1, int(limit)))
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# State transitions
# ---------------------------------------------------------------------------

def claim_task(
    task_id: str, *, now: Any, stale_before: Any = None
) -> dict[str, Any] | None:
    """Atomically move one due task to ``CLAIMED`` and bump ``attempts``.

    Reclaiming a stale ``CLAIMED`` row does not bump ``attempts`` a second
    time (the crashed attempt was already counted when it was first claimed).
    Returns the freshly claimed row or ``None`` when another worker won.
    """
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    conn = get_connection()
    with conn:
        if stale_before is None:
            cursor = conn.execute(
                """
                UPDATE news_time_tasks
                SET status = 'CLAIMED', claimed_at = ?, updated_at = ?,
                    attempts = attempts + 1
                WHERE task_id = ? AND status = 'PENDING' AND due_at <= ?
                """,
                (now_iso, now_iso, str(task_id), now_iso),
            )
        else:
            stale_iso = iso_utc(stale_before, name="stale_before")
            cursor = conn.execute(
                """
                UPDATE news_time_tasks
                SET status = 'CLAIMED', claimed_at = ?, updated_at = ?,
                    attempts = CASE WHEN status = 'CLAIMED' THEN attempts ELSE attempts + 1 END
                WHERE task_id = ? AND due_at <= ?
                  AND (status = 'PENDING'
                       OR (status = 'CLAIMED' AND (claimed_at IS NULL OR claimed_at <= ?)))
                """,
                (now_iso, now_iso, str(task_id), now_iso, stale_iso),
            )
        changed = cursor.rowcount
    if changed <= 0:
        return None
    return get_task(task_id)


def complete_task(
    task_id: str,
    *,
    now: Any,
    result: Mapping[str, Any] | str | None = None,
    status: str = "DONE",
) -> bool:
    if status not in ("DONE", "CANCELLED", "EXPIRED", "FAILED"):
        raise ValueError(f"invalid terminal status {status!r}")
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    conn = get_connection()
    with conn:
        cursor = conn.execute(
            """
            UPDATE news_time_tasks
            SET status = ?, completed_at = ?, result_json = ?, updated_at = ?,
                last_error = CASE WHEN ? = 'FAILED' THEN COALESCE(last_error, 'HANDLER_FAILED') ELSE last_error END
            WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
            """,
            (status, now_iso, _json_text(result), now_iso, status, str(task_id)),
        )
    return cursor.rowcount > 0


def reschedule_task(
    task_id: str,
    *,
    due_at: Any,
    now: Any,
    result: Mapping[str, Any] | str | None = None,
    decrement_attempts: bool = True,
) -> bool:
    """Return a claimed task to ``PENDING`` at a new room-clock instant."""
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    due_iso = iso_utc(due_at, name="due_at")
    attempts_sql = (
        "attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END"
        if decrement_attempts
        else "attempts = attempts"
    )
    result_sql = "result_json = COALESCE(?, result_json)" if result is not None else "result_json = result_json"
    params: list[Any] = [due_iso, now_iso]
    if result is not None:
        params.append(_json_text(result))
    params.append(str(task_id))
    conn = get_connection()
    with conn:
        cursor = conn.execute(
            f"""
            UPDATE news_time_tasks
            SET status = 'PENDING', due_at = ?, claimed_at = NULL, completed_at = NULL,
                updated_at = ?, {attempts_sql}, {result_sql}
            WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
            """,
            tuple(params),
        )
    return cursor.rowcount > 0


def expire_task(
    task_id: str,
    *,
    now: Any,
    reason: str = "EXPIRED",
    result: Mapping[str, Any] | str | None = None,
) -> bool:
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    payload = result if result is not None else {
        "status": "EXPIRED",
        "missed": True,
        "reason": str(reason),
    }
    conn = get_connection()
    with conn:
        cursor = conn.execute(
            """
            UPDATE news_time_tasks
            SET status = 'EXPIRED', completed_at = ?, updated_at = ?,
                result_json = ?, last_error = COALESCE(last_error, ?)
            WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
            """,
            (now_iso, now_iso, _json_text(payload), str(reason), str(task_id)),
        )
    return cursor.rowcount > 0


def cancel_task(
    task_id: str,
    *,
    now: Any,
    reason: str = "CANCELLED",
    result: Mapping[str, Any] | str | None = None,
) -> bool:
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    payload = result if result is not None else {
        "status": "CANCELLED",
        "reason": str(reason),
    }
    conn = get_connection()
    with conn:
        cursor = conn.execute(
            """
            UPDATE news_time_tasks
            SET status = 'CANCELLED', completed_at = ?, updated_at = ?,
                result_json = ?, last_error = ?
            WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
            """,
            (now_iso, now_iso, _json_text(payload), str(reason), str(task_id)),
        )
    return cursor.rowcount > 0


def fail_task(
    task_id: str,
    *,
    now: Any,
    error: str,
    retry_at: Any = None,
    result: Mapping[str, Any] | str | None = None,
) -> bool:
    """Record a handler failure; ``retry_at`` keeps the task retryable."""
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    conn = get_connection()
    with conn:
        if retry_at is not None:
            retry_iso = iso_utc(retry_at, name="retry_at")
            payload = result if result is not None else {
                "status": "RETRY",
                "error": str(error),
                "retry_at": retry_iso,
            }
            cursor = conn.execute(
                """
                UPDATE news_time_tasks
                SET status = 'PENDING', due_at = ?, claimed_at = NULL,
                    updated_at = ?, last_error = ?, result_json = ?
                WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
                """,
                (retry_iso, now_iso, str(error), _json_text(payload), str(task_id)),
            )
        else:
            payload = result if result is not None else {
                "status": "FAILED",
                "error": str(error),
            }
            cursor = conn.execute(
                """
                UPDATE news_time_tasks
                SET status = 'FAILED', completed_at = ?, updated_at = ?,
                    last_error = ?, result_json = ?
                WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
                """,
                (now_iso, now_iso, str(error), _json_text(payload), str(task_id)),
            )
    return cursor.rowcount > 0


def expire_overdue_tasks(now: Any) -> list[dict[str, Any]]:
    """Mark active tasks whose deadline has passed as ``EXPIRED``.

    The deadline is inclusive: at ``expires_at`` the opportunity is already
    missed (设计/26 §8.1 "到达截止瞬间即过期").
    """
    ensure_schema()
    now_iso = iso_utc(now, name="now")
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT * FROM news_time_tasks
        WHERE status IN ('PENDING', 'CLAIMED')
          AND expires_at IS NOT NULL AND expires_at <= ?
        ORDER BY due_at ASC, rowid ASC
        """,
        (now_iso,),
    ).fetchall()
    expired: list[dict[str, Any]] = []
    if not rows:
        return expired
    with conn:
        for row in rows:
            item = dict(row)
            payload = {
                "status": "EXPIRED",
                "missed": True,
                "reason": "EXPIRED",
                "expires_at": item.get("expires_at"),
            }
            cursor = conn.execute(
                """
                UPDATE news_time_tasks
                SET status = 'EXPIRED', completed_at = ?, updated_at = ?,
                    result_json = ?, last_error = COALESCE(last_error, 'EXPIRED')
                WHERE task_id = ? AND status IN ('PENDING', 'CLAIMED')
                """,
                (now_iso, now_iso, _json_text(payload), item["task_id"]),
            )
            if cursor.rowcount > 0:
                item["status"] = "EXPIRED"
                item["completed_at"] = now_iso
                item["result_json"] = _json_text(payload)
                expired.append(item)
    return expired


# ---------------------------------------------------------------------------
# Counters / stats
# ---------------------------------------------------------------------------

def count_pending(kinds: Iterable[str] | None = None) -> int:
    conn = get_connection()
    if not _table_exists(conn):
        return 0
    if kinds:
        values = [str(k) for k in kinds]
        sql = (
            "SELECT COUNT(*) FROM news_time_tasks WHERE status IN ('PENDING','CLAIMED') "
            "AND kind IN (" + ",".join("?" for _ in values) + ")"
        )
        row = conn.execute(sql, tuple(values)).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM news_time_tasks WHERE status IN ('PENDING','CLAIMED')"
        ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def count_due(now: Any, *, stale_before: Any = None) -> int:
    conn = get_connection()
    if not _table_exists(conn):
        return 0
    now_iso = iso_utc(now, name="now")
    if stale_before is None:
        row = conn.execute(
            "SELECT COUNT(*) FROM news_time_tasks WHERE status = 'PENDING' AND due_at <= ?",
            (now_iso,),
        ).fetchone()
    else:
        stale_iso = iso_utc(stale_before, name="stale_before")
        row = conn.execute(
            """
            SELECT COUNT(*) FROM news_time_tasks
            WHERE (status = 'PENDING' AND due_at <= ?)
               OR (status = 'CLAIMED' AND due_at <= ? AND (claimed_at IS NULL OR claimed_at <= ?))
            """,
            (now_iso, now_iso, stale_iso),
        ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def backlog_stats(now: Any) -> dict[str, Any]:
    """Bounded backlog/latency snapshot for tick results and logs."""
    conn = get_connection()
    if not _table_exists(conn):
        now_iso = iso_utc(now, name="now")
        return {
            "now": now_iso,
            "pending": 0,
            "due": 0,
            "claimed": 0,
            "terminal": 0,
            "oldest_pending_due": None,
            "max_wait_seconds": 0.0,
        }
    now_iso = iso_utc(now, name="now")
    row = conn.execute(
        """
        SELECT
            SUM(CASE WHEN status IN ('PENDING','CLAIMED') THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN status = 'PENDING' AND due_at <= ? THEN 1 ELSE 0 END) AS due,
            SUM(CASE WHEN status = 'CLAIMED' THEN 1 ELSE 0 END) AS claimed,
            SUM(CASE WHEN status IN ('DONE','FAILED','CANCELLED','EXPIRED') THEN 1 ELSE 0 END) AS terminal,
            MIN(CASE WHEN status IN ('PENDING','CLAIMED') THEN due_at END) AS oldest_pending_due
        FROM news_time_tasks
        """,
        (now_iso,),
    ).fetchone()
    data = dict(row) if row is not None else {}
    pending = int(data.get("pending") or 0)
    due = int(data.get("due") or 0)
    oldest = data.get("oldest_pending_due")
    max_wait = 0.0
    if oldest:
        try:
            max_wait = max(0.0, (parse_utc(now_iso) - parse_utc(oldest)).total_seconds())
        except ValueError:
            max_wait = 0.0
    return {
        "now": now_iso,
        "pending": pending,
        "due": due,
        "claimed": int(data.get("claimed") or 0),
        "terminal": int(data.get("terminal") or 0),
        "oldest_pending_due": oldest,
        "max_wait_seconds": round(max_wait, 3),
    }


__all__ = [
    "ACTIVE_STATUSES",
    "STATUSES",
    "TERMINAL_STATUSES",
    "backlog_stats",
    "cancel_task",
    "claim_task",
    "complete_task",
    "count_due",
    "count_pending",
    "ensure_schema",
    "enqueue_task",
    "expire_overdue_tasks",
    "expire_task",
    "fail_task",
    "get_task",
    "get_task_by_dedupe",
    "init_news_time_schema",
    "iso_utc",
    "list_due_tasks",
    "list_tasks",
    "parse_utc",
    "reschedule_task",
]
