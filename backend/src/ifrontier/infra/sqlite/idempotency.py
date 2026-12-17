"""Business idempotency records for player-facing news write operations.

Protocol (see also ``docs/api_reference.md`` and the handover notes):

* A caller may attach a stable request key either as the HTTP header
  ``Idempotency-Key`` or as the top-level body field ``request_id``.  When
  both are present they must agree.
* A key is scoped to ``(actor, endpoint, request_key)`` inside the current
  room database.  The actor is the account that performs the operation
  (``buyer_user_id`` / ``editor_id`` / ``from_actor_id`` / ``actor_id`` /
  ``granter_id`` / ``from_user_id`` / ``author_id``).  ``alice`` and
  ``user:alice`` are the same actor.  A different actor, or the same key on a
  different endpoint, is a different operation and never conflicts.
* The payload fingerprint is the canonical JSON (sorted keys, compact
  separators) of the effective request model without ``request_id``.  It is
  not a content-based dedupe: two *different* keys with the same content are
  two legitimate operations and both run (and both charge, where the endpoint
  charges).
* Same key + same actor + same endpoint + same payload returns the first
  successful response (same status code, body, core ids) without replaying
  any business effect.  The response carries ``Idempotent-Replayed: true``.
* Same key with a different payload is rejected with HTTP 409
  (``IDEMPOTENCY_KEY_CONFLICT``) before any side effect.
* A request without a key keeps the legacy behaviour exactly.

Storage and crash model
-----------------------

The table is created lazily in the room SQLite file; ``schema.py`` is not
touched.  A keyed request first takes a short write transaction
(``BEGIN IMMEDIATE``) to create an ``IN_PROGRESS`` claim row and commit it.
The business effects then run inside the caller's normal ``transaction()``
and the *same* transaction flips the claim to ``DONE`` and stores the
response body/summary (``Guard.finalize``).  Consequences:

* A committed business effect always carries its replayable response: there
  is no window where money moved but the idempotency result was not saved.
  If the commit fails, both roll back and a retry can execute.
* If the business step raises (validation, insufficient cash, ...), the
  enclosing transaction rolls back, ``Guard.close`` deletes the
  ``IN_PROGRESS`` claim and the same key may be retried successfully.
* If the process dies between the claim and the business commit, the row
  stays ``IN_PROGRESS``.  Another request gets HTTP 409
  (``IDEMPOTENCY_IN_PROGRESS``) until the claim lease (default 120s,
  ``IF_IDEMPOTENCY_CLAIM_LEASE_SECONDS``) expires; a retry then takes the
  claim over by replacing ``claim_token``.  The original worker's
  ``finalize`` is conditioned on its old token, so it cannot commit a second
  time: it fails and rolls back its business transaction.
* In-process concurrent requests with the same key serialise on a
  short-lived per-key lock; the waiter then either replays the committed
  result or conflicts.  Cross-process concurrency is serialised by SQLite's
  ``BEGIN IMMEDIATE`` write lock (busy timeout 5s, then 409 retry).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from uuid import uuid4

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite import schema_guard
from ifrontier.infra.sqlite.db import get_connection, room_id_var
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

_log = get_logger(__name__)

TABLE_NAME = "request_idempotency"
STATE_IN_PROGRESS = "IN_PROGRESS"
STATE_DONE = "DONE"

DEFAULT_CLAIM_LEASE_SECONDS = 120.0
MAX_REQUEST_KEY_LENGTH = 200
REQUEST_ID_FIELD = "request_id"

_TABLE_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE_NAME} (
    actor TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    claim_token TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '{STATE_IN_PROGRESS}',
    response_status INTEGER,
    response_body_json TEXT,
    response_summary_json TEXT,
    created_at TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (actor, endpoint, request_key)
)
"""

_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS idx_{TABLE_NAME}_created_at "
    f"ON {TABLE_NAME}(created_at)"
)


class IdempotencyError(Exception):
    """A request-key problem that maps directly to an HTTP error."""

    def __init__(self, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = int(status_code)


class IdempotencyConflict(IdempotencyError):
    """Same key was already used with a different payload / different claim."""


class IdempotencyInProgress(IdempotencyError):
    """A keyed request is still executing (or the SQLite write lock is busy)."""


@dataclass(frozen=True)
class Replay:
    """Stored first response for an idempotency key."""

    status_code: int
    body: Dict[str, Any]


@dataclass(frozen=True)
class _Decision:
    replay: Optional[Replay] = None
    claim_token: Optional[str] = None


# ---------------------------------------------------------------------------
# Key / payload normalisation
# ---------------------------------------------------------------------------


def canonical_actor(value: Any) -> str:
    """Stable actor identity: ``alice`` and ``user:alice`` are one player."""
    raw = str(value or "").strip().lower()
    if raw.startswith("user:"):
        raw = raw[5:]
    return raw


def _normalize_endpoint(value: Any) -> str:
    endpoint = str(value or "").strip()
    if not endpoint:
        raise IdempotencyError("IDEMPOTENCY_ENDPOINT_REQUIRED: endpoint is required", status_code=400)
    return endpoint


def normalize_request_key(value: Any) -> Optional[str]:
    """Normalise a request key; blank means "no key" (legacy request)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > MAX_REQUEST_KEY_LENGTH:
        raise IdempotencyError(
            f"IDEMPOTENCY_KEY_INVALID: request key must be at most {MAX_REQUEST_KEY_LENGTH} characters",
            status_code=400,
        )
    if any(ord(ch) < 32 for ch in text):
        raise IdempotencyError(
            "IDEMPOTENCY_KEY_INVALID: request key must not contain control characters",
            status_code=400,
        )
    return text


def resolve_request_key(header_value: Any, body_value: Any) -> Optional[str]:
    """Pick the key carried by ``Idempotency-Key`` or body ``request_id``.

    Two different carriers with different values are a client bug and are
    rejected instead of silently choosing one.
    """
    header_key = normalize_request_key(header_value)
    body_key = normalize_request_key(body_value)
    if header_key is not None and body_key is not None and header_key != body_key:
        raise IdempotencyError(
            "IDEMPOTENCY_KEY_CONFLICT: Idempotency-Key header and request_id body field disagree",
            status_code=400,
        )
    return header_key if header_key is not None else body_key


def canonical_payload_json(payload: Any) -> str:
    """Canonical JSON of the effective request body (excluding the key field)."""
    if isinstance(payload, Mapping):
        cleaned: Any = {
            str(key): value
            for key, value in payload.items()
            if str(key) != REQUEST_ID_FIELD
        }
    else:
        cleaned = payload
    return json.dumps(
        cleaned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def request_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_payload_json(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Schema / transactions / per-key lock
# ---------------------------------------------------------------------------


def _table_exists(conn: Any) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (TABLE_NAME,),
    ).fetchone()
    return row is not None


_SCHEMA_SQL = _TABLE_SQL.strip() + ";\n" + _INDEX_SQL.strip() + ";\n"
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


def tables_ready() -> bool:
    """Read-only probe: is the idempotency table present?  No DDL, no commit."""
    return tables_exist(get_connection(), _SCHEMA_TABLE_NAMES)


def schema_ready() -> bool:
    """Read-only probe: table and index present?  No DDL, no commit."""
    return schema_guard.schema_ready(
        get_connection(), _SCHEMA_TABLE_NAMES, _REQUIRED_INDEX_NAMES
    )


def schema_missing() -> tuple[list[str], list[str]]:
    return _schema_state(get_connection())


def _ensure_schema(
    conn: Any, *, readonly: bool = False, force: bool = False
) -> None:
    if readonly:
        missing_tables, _ = missing_objects(conn, _SCHEMA_TABLE_NAMES)
        if missing_tables:
            raise SchemaNotInitializedError(
                "idempotency",
                missing_tables,
                in_transaction=in_transaction(conn),
                migration="schema.init_schema()/init_idempotency_schema()",
                readonly=True,
            )
        return
    if not force and _READY_CACHE.contains(conn):
        return
    missing_tables, missing_indexes = _schema_state(conn)
    if missing_tables:
        if in_transaction(conn):
            raise SchemaNotInitializedError(
                "idempotency",
                missing_tables,
                in_transaction=True,
                migration="schema.init_schema()/init_idempotency_schema()",
            )
        execute_ddl_atomic(conn, _TABLE_STATEMENTS)
        missing_tables, missing_indexes = _schema_state(conn)
    if missing_indexes:
        execute_optional_indexes(conn, _INDEX_STATEMENTS, missing_indexes)
    missing_tables, missing_indexes = _schema_state(conn)
    if not missing_tables and not missing_indexes and not in_transaction(conn):
        _READY_CACHE.add(conn)


def ensure_schema(*, readonly: bool = False, force: bool = False) -> None:
    """Create/migrate the idempotency table transaction-safely.

    Missing tables inside a caller transaction raise
    :class:`SchemaNotInitializedError`; outside a transaction the table/index
    are created in one atomic transaction.  ``readonly=True`` only probes
    ``sqlite_master``.
    """
    _ensure_schema(get_connection(), readonly=readonly, force=force)


def init_idempotency_schema(conn: Optional[Any] = None) -> None:
    """Create/repair the idempotency table (explicit init/migration entry point)."""
    _ensure_schema(conn if conn is not None else get_connection(), force=True)


def _begin_write(conn: Any) -> str:
    if bool(getattr(conn, "in_transaction", False)):
        conn.execute("SAVEPOINT sp_idempotency")
        return "savepoint"
    conn.execute("BEGIN IMMEDIATE")
    return "begin"


def _commit_write(conn: Any, kind: str) -> None:
    if kind == "begin":
        conn.execute("COMMIT")
    else:
        conn.execute("RELEASE SAVEPOINT sp_idempotency")


def _rollback_write(conn: Any, kind: str) -> None:
    if kind == "begin":
        conn.execute("ROLLBACK")
    else:
        conn.execute("ROLLBACK TO SAVEPOINT sp_idempotency")
        conn.execute("RELEASE SAVEPOINT sp_idempotency")


def _safe_rollback(conn: Any, kind: Optional[str]) -> None:
    if kind is None:
        return
    try:
        _rollback_write(conn, kind)
    except Exception:  # pragma: no cover - defensive cleanup
        pass


def _is_busy_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _lease_seconds() -> float:
    raw = str(os.getenv("IF_IDEMPOTENCY_CLAIM_LEASE_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_CLAIM_LEASE_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_CLAIM_LEASE_SECONDS
    return max(0.0, value)


def _claim_expired(claimed_at: Any, lease_seconds: float) -> bool:
    if lease_seconds <= 0:
        return True
    try:
        claimed = datetime.fromisoformat(str(claimed_at))
    except (TypeError, ValueError):
        return True
    if claimed.tzinfo is None:
        claimed = claimed.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - claimed.astimezone(timezone.utc)).total_seconds()
    return age >= lease_seconds


# Per-key re-entrant-free short-lived locks.  The registry entry is removed
# once no thread holds or waits on it so idle keys do not accumulate.
_LOCKS: Dict[Tuple[str, str, str, str], list] = {}
_LOCKS_GUARD = threading.Lock()


def _acquire_lock(lock_key: Tuple[str, str, str, str]) -> None:
    with _LOCKS_GUARD:
        entry = _LOCKS.get(lock_key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _LOCKS[lock_key] = entry
        entry[1] += 1
        lock = entry[0]
    lock.acquire()


def _release_lock(lock_key: Optional[Tuple[str, str, str, str]]) -> None:
    if lock_key is None:
        return
    lock: Optional[threading.Lock] = None
    with _LOCKS_GUARD:
        entry = _LOCKS.get(lock_key)
        if entry is not None:
            entry[1] -= 1
            if entry[1] <= 0:
                _LOCKS.pop(lock_key, None)
            lock = entry[0]
    if lock is not None:
        lock.release()


# ---------------------------------------------------------------------------
# Response conversion
# ---------------------------------------------------------------------------


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _response_body(response: Any) -> Dict[str, Any]:
    if response is None:
        return {}
    if isinstance(response, Mapping):
        return dict(response)
    dump = getattr(response, "model_dump", None)
    if callable(dump):
        try:
            body = dump(mode="json")
        except TypeError:  # pragma: no cover - non-pydantic model_dump
            body = dump()
        if isinstance(body, Mapping):
            return dict(body)
    raise TypeError("idempotent response must be a mapping or pydantic model")


def _response_summary(
    *,
    endpoint: str,
    actor: str,
    request_key: str,
    status_code: int,
    body: Mapping[str, Any],
) -> Dict[str, Any]:
    summary: Dict[str, Any] = {
        "endpoint": endpoint,
        "actor": actor,
        "request_key": request_key,
        "status_code": int(status_code),
    }
    for name, value in body.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            summary[str(name)] = value
    return summary


def _load_json_dict(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


class Guard:
    """Handle returned by :func:`start` for one keyed (or legacy) request.

    Usage inside an HTTP handler::

        guard = start(...)
        try:
            if guard.replay is not None:
                return replay_response(guard.replay)
            with transaction():
                response = ...
                guard.finalize(response)
            guard.mark_committed()
            await broadcast(...)
            return response
        finally:
            guard.close()
    """

    def __init__(
        self,
        *,
        endpoint: str,
        actor: str,
        request_key: Optional[str],
        enabled: bool,
        replay: Optional[Replay] = None,
        claim_token: Optional[str] = None,
        lock_key: Optional[Tuple[str, str, str, str]] = None,
    ) -> None:
        self._endpoint = endpoint
        self._actor = actor
        self._request_key = request_key
        self._enabled = bool(enabled)
        self._replay = replay
        self._claim_token = claim_token
        self._lock_key = lock_key
        self._committed = False
        self._finalized = False
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def replay(self) -> Optional[Replay]:
        return self._replay

    @property
    def request_key(self) -> Optional[str]:
        return self._request_key

    @property
    def endpoint(self) -> str:
        return self._endpoint

    @property
    def actor(self) -> str:
        return self._actor

    def finalize(self, response: Any, *, status_code: int = 200) -> None:
        """Store the response in the *current* business transaction.

        Must be called while the caller's ``transaction()`` is still open, so
        the business effects and the ``DONE`` marker commit atomically.
        """
        if not self._enabled or self._replay is not None:
            return
        if self._finalized:
            raise RuntimeError("idempotency guard already finalized")
        if not self._claim_token:
            raise RuntimeError("idempotency guard has no claim token")
        conn = get_connection()
        if not bool(getattr(conn, "in_transaction", False)):
            raise RuntimeError(
                "idempotency finalize() must be called inside an open database transaction"
            )
        body = _response_body(response)
        summary = _response_summary(
            endpoint=self._endpoint,
            actor=self._actor,
            request_key=str(self._request_key or ""),
            status_code=int(status_code),
            body=body,
        )
        now = _utc_now_iso()
        cursor = conn.execute(
            f"""
            UPDATE {TABLE_NAME}
            SET state = ?, response_status = ?, response_body_json = ?,
                response_summary_json = ?, completed_at = ?
            WHERE actor = ? AND endpoint = ? AND request_key = ?
              AND claim_token = ? AND state = ?
            """,
            (
                STATE_DONE,
                int(status_code),
                _json_dumps(body),
                _json_dumps(summary),
                now,
                self._actor,
                self._endpoint,
                self._request_key,
                self._claim_token,
                STATE_IN_PROGRESS,
            ),
        )
        if int(getattr(cursor, "rowcount", 0) or 0) != 1:
            raise IdempotencyConflict(
                "IDEMPOTENCY_CLAIM_LOST: this request key was taken over by another attempt; retry"
            )
        self._finalized = True

    def mark_committed(self) -> None:
        """Mark the business transaction as successfully committed."""
        self._committed = True

    def close(self) -> None:
        """Release resources; delete an uncommitted claim so retry can run."""
        if self._closed:
            return
        self._closed = True
        try:
            if (
                self._enabled
                and self._claim_token
                and not self._committed
                and self._replay is None
            ):
                _abort_claim(
                    actor=self._actor,
                    endpoint=self._endpoint,
                    request_key=str(self._request_key or ""),
                    claim_token=self._claim_token,
                )
        except Exception as exc:  # pragma: no cover - cleanup must not mask root cause
            _log.warning("Failed to release idempotency claim for %s: %s", self._request_key, exc)
        finally:
            lock_key = self._lock_key
            self._lock_key = None
            _release_lock(lock_key)


# ---------------------------------------------------------------------------
# Public operations
# ---------------------------------------------------------------------------


def peek(
    *,
    endpoint: str,
    actor: Any,
    request_key: Any,
    payload: Any,
) -> Optional[Replay]:
    """Read-only replay check used before business preconditions run.

    Returns the stored response when the key already committed with the same
    payload; returns ``None`` when the key is unknown or still in progress;
    raises :class:`IdempotencyConflict` when the payload differs.
    """
    key = normalize_request_key(request_key)
    if key is None:
        return None
    ep = _normalize_endpoint(endpoint)
    act = canonical_actor(actor)
    if not act:
        raise IdempotencyError(
            "IDEMPOTENCY_ACTOR_REQUIRED: a stable actor is required for a keyed request",
            status_code=400,
        )
    digest = request_hash(payload)
    conn = get_connection()
    if not _table_exists(conn):
        return None
    row = conn.execute(
        f"""
        SELECT request_hash, state, response_status, response_body_json
        FROM {TABLE_NAME}
        WHERE actor = ? AND endpoint = ? AND request_key = ?
        """,
        (act, ep, key),
    ).fetchone()
    if row is None:
        return None
    if str(row["request_hash"] or "") != digest:
        raise IdempotencyConflict(
            "IDEMPOTENCY_KEY_CONFLICT: this request key was already used with a different request payload"
        )
    if str(row["state"] or "") == STATE_DONE:
        return Replay(
            status_code=int(row["response_status"] or 200),
            body=_load_json_dict(row["response_body_json"]),
        )
    return None


def _claim_or_replay(
    *,
    actor: str,
    endpoint: str,
    request_key: str,
    digest: str,
    lease_seconds: float,
) -> _Decision:
    conn = get_connection()
    _ensure_schema(conn)
    now = _utc_now_iso()
    claim_token = str(uuid4())
    tx_kind: Optional[str] = None
    try:
        tx_kind = _begin_write(conn)
        row = conn.execute(
            f"""
            SELECT request_hash, state, response_status, response_body_json,
                   claim_token, claimed_at
            FROM {TABLE_NAME}
            WHERE actor = ? AND endpoint = ? AND request_key = ?
            """,
            (actor, endpoint, request_key),
        ).fetchone()
        if row is None:
            conn.execute(
                f"""
                INSERT INTO {TABLE_NAME} (
                    actor, endpoint, request_key, request_hash, claim_token,
                    state, created_at, claimed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    actor,
                    endpoint,
                    request_key,
                    digest,
                    claim_token,
                    STATE_IN_PROGRESS,
                    now,
                    now,
                ),
            )
            _commit_write(conn, tx_kind)
            return _Decision(claim_token=claim_token)

        if str(row["request_hash"] or "") != digest:
            _rollback_write(conn, tx_kind)
            raise IdempotencyConflict(
                "IDEMPOTENCY_KEY_CONFLICT: this request key was already used with a different request payload"
            )

        if str(row["state"] or "") == STATE_DONE:
            replay = Replay(
                status_code=int(row["response_status"] or 200),
                body=_load_json_dict(row["response_body_json"]),
            )
            _rollback_write(conn, tx_kind)
            return _Decision(replay=replay)

        if _claim_expired(row["claimed_at"], lease_seconds):
            cursor = conn.execute(
                f"""
                UPDATE {TABLE_NAME}
                SET claim_token = ?, claimed_at = ?, request_hash = ?
                WHERE actor = ? AND endpoint = ? AND request_key = ?
                  AND state = ? AND claim_token = ?
                """,
                (
                    claim_token,
                    now,
                    digest,
                    actor,
                    endpoint,
                    request_key,
                    STATE_IN_PROGRESS,
                    str(row["claim_token"] or ""),
                ),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) == 1:
                _commit_write(conn, tx_kind)
                return _Decision(claim_token=claim_token)

        _rollback_write(conn, tx_kind)
        raise IdempotencyInProgress(
            "IDEMPOTENCY_IN_PROGRESS: an identical keyed request is still executing; retry shortly"
        )
    except IdempotencyError:
        raise
    except sqlite3.OperationalError as exc:
        _safe_rollback(conn, tx_kind)
        if _is_busy_error(exc):
            raise IdempotencyInProgress(
                "IDEMPOTENCY_IN_PROGRESS: the idempotency store is busy; retry shortly"
            ) from exc
        raise
    except sqlite3.IntegrityError as exc:
        # A concurrent writer won the claim between our check and insert; the
        # caller may retry and will then observe the winner's row.
        _safe_rollback(conn, tx_kind)
        raise IdempotencyInProgress(
            "IDEMPOTENCY_IN_PROGRESS: another attempt claimed this key concurrently; retry shortly"
        ) from exc
    except Exception:
        _safe_rollback(conn, tx_kind)
        raise


def start(
    *,
    endpoint: str,
    actor: Any,
    request_key: Any,
    payload: Any,
    lease_seconds: Optional[float] = None,
) -> Guard:
    """Claim a request key, or prepare a replay guard.

    Without a key this returns a disabled guard so handlers keep one code
    path for legacy clients.
    """
    key = normalize_request_key(request_key)
    ep = _normalize_endpoint(endpoint)
    act = canonical_actor(actor)
    if key is None:
        return Guard(endpoint=ep, actor=act, request_key=None, enabled=False)
    if not act:
        raise IdempotencyError(
            "IDEMPOTENCY_ACTOR_REQUIRED: a stable actor is required for a keyed request",
            status_code=400,
        )
    digest = request_hash(payload)
    lease = _lease_seconds() if lease_seconds is None else max(0.0, float(lease_seconds))
    lock_key = (str(room_id_var.get()), act, ep, key)
    _acquire_lock(lock_key)
    try:
        decision = _claim_or_replay(
            actor=act,
            endpoint=ep,
            request_key=key,
            digest=digest,
            lease_seconds=lease,
        )
    except Exception:
        _release_lock(lock_key)
        raise
    if decision.replay is not None:
        _release_lock(lock_key)
        return Guard(
            endpoint=ep,
            actor=act,
            request_key=key,
            enabled=True,
            replay=decision.replay,
        )
    return Guard(
        endpoint=ep,
        actor=act,
        request_key=key,
        enabled=True,
        claim_token=decision.claim_token,
        lock_key=lock_key,
    )


def _abort_claim(*, actor: str, endpoint: str, request_key: str, claim_token: str) -> None:
    conn = get_connection()
    _ensure_schema(conn)
    tx_kind: Optional[str] = None
    try:
        tx_kind = _begin_write(conn)
        conn.execute(
            f"""
            DELETE FROM {TABLE_NAME}
            WHERE actor = ? AND endpoint = ? AND request_key = ?
              AND claim_token = ? AND state = ?
            """,
            (actor, endpoint, request_key, claim_token, STATE_IN_PROGRESS),
        )
        _commit_write(conn, tx_kind)
    except Exception:
        _safe_rollback(conn, tx_kind)
        raise


def get_record(
    *,
    actor: Any,
    endpoint: str,
    request_key: Any,
) -> Optional[Dict[str, Any]]:
    """Read one idempotency record (for tests / diagnostics)."""
    key = normalize_request_key(request_key)
    if key is None:
        return None
    conn = get_connection()
    if not _table_exists(conn):
        return None
    row = conn.execute(
        f"SELECT * FROM {TABLE_NAME} WHERE actor = ? AND endpoint = ? AND request_key = ?",
        (canonical_actor(actor), _normalize_endpoint(endpoint), key),
    ).fetchone()
    if row is None:
        return None
    record = dict(row)
    for field, target in (
        ("response_body_json", "response_body"),
        ("response_summary_json", "response_summary"),
    ):
        raw = record.pop(field, None)
        try:
            record[target] = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            record[target] = None
    return record


def count_records() -> int:
    conn = get_connection()
    if not _table_exists(conn):
        return 0
    row = conn.execute(f"SELECT COUNT(*) AS c FROM {TABLE_NAME}").fetchone()
    return int(row["c"]) if row is not None else 0
