from __future__ import annotations

import sqlite3
import threading
import contextvars
import os
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional, Dict
from uuid import uuid4

# 房间上下文变量，默认 fallback 到 "default"
room_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("room_id", default="default")

# 标记当前是否处于外层统一事务中，供 DB 函数判断是否跳过内部 with conn
_transaction_active: contextvars.ContextVar[bool] = contextvars.ContextVar("transaction_active", default=False)

_TLS = threading.local()

# Thread-safe registry of every live room connection created by this process.
#
# ``_TLS.conns`` remains the fast per-thread cache used by ``get_connection``.
# The registry mirrors those caches so that a room stop can close connections
# opened by worker threads (e.g. schedulers running through
# ``asyncio.to_thread``), which the old per-thread close path could not reach.
# Keys are ``id(connection)`` values so a thread's ``ThreadPoolExecutor``
# ident reuse or a stale TLS entry can never alias a newer connection.
# Weak values keep a dead worker thread's abandoned connection collectable
# (and closable by its finalizer) while every connection that a live thread
# still holds in its TLS cache remains reachable for room shutdown.
_CONN_REGISTRY: Dict[str, "weakref.WeakValueDictionary[int, _TransactionAwareConnection]"] = {}
_CONN_REGISTRY_LOCK = threading.RLock()


def is_transaction_active() -> bool:
    return _transaction_active.get()


@contextmanager
def transaction():
    """开始一个统一写事务。内部 DB 函数可通过 is_transaction_active() 判断并跳过自己的 with conn。

    Uses ``BEGIN IMMEDIATE`` so the write lock is acquired up front.  A
    deferred ``BEGIN`` that reads and then writes fails immediately with
    ``SQLITE_BUSY`` if another connection (a room scheduler tick, news tick,
    etc.) commits in between: SQLite cannot apply ``busy_timeout`` while
    upgrading a read snapshot to a write transaction.  With IMMEDIATE every
    room writer serializes through the busy timeout and read-then-write
    transactions (for example HTTP information writes) can no longer deadlock
    against production scheduler writes.

    Transaction state always mirrors the real connection state: the
    contextvar is reset even when acquiring the write lock (``BEGIN
    IMMEDIATE``), ``commit()`` or ``rollback()`` raises.  If rollback itself
    fails (for example a closed/broken handle), the wrapper is marked closed
    and the next ``get_connection()`` reconnects instead of leaving a hidden
    transaction behind.  A nested ``transaction()`` on the same context is
    scoped as a savepoint of the outer transaction; ``savepoint(conn)`` stays
    the explicit low-level primitive.
    """
    if is_transaction_active():
        conn = get_connection()
        with savepoint(conn) as tx:
            yield tx
        return
    conn = get_connection()
    token = _transaction_active.set(True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            _rollback_for_transaction(conn)
            raise
        try:
            conn.commit()
        except BaseException:
            _rollback_for_transaction(conn)
            raise
    finally:
        _transaction_active.reset(token)


def _rollback_for_transaction(conn: Any) -> None:
    """Best-effort rollback that never masks the caller's original error.

    If SQLite cannot roll back (closed/broken connection or I/O failure), close
    the cached wrapper so a later ``get_connection()`` opens a clean handle;
    otherwise ``_transaction_active`` would say "idle" while the connection
    still had an open transaction.
    """
    try:
        conn.rollback()
    except Exception:
        try:
            conn.mark_closed()
            conn.close()
        except Exception:
            pass


@contextmanager
def savepoint(conn: sqlite3.Connection):
    """Create a savepoint inside an active transaction.

    On error the savepoint is rolled back *and released* so a caught inner
    failure does not leave an ever-growing savepoint stack on the outer
    transaction.  The original exception is re-raised; rollback/release
    failures never mask it.  The outer transaction remains governed by its
    owner.
    """
    name = f"sp_{uuid4().hex[:16]}"
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield conn
    except BaseException:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        except Exception:
            pass
        try:
            conn.execute(f"RELEASE SAVEPOINT {name}")
        except Exception:
            pass
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {name}")


def _get_db_path(room_id: str) -> Path:
    # Tests set IF_ROOM_DATA_ROOT to a per-process temporary directory so even
    # code paths that never run through a test fixture cannot reach the
    # production save.  Production leaves it unset.
    override = (os.environ.get("IF_ROOM_DATA_ROOT") or "").strip()
    if override:
        data_root = Path(override)
        data_dir = data_root if room_id == "default" else data_root / "rooms" / room_id
    else:
        base = Path(__file__).resolve().parents[4]
        if room_id == "default":
            # 兼容现有单局数据路径
            data_dir = base / "data"
        else:
            # 按房间隔离的数据路径
            data_dir = base / "data" / "rooms" / room_id
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "ledger.db"


class _TransactionAwareConnection:
    """包装 sqlite3.Connection，当处于外层统一事务时，with conn 不再 commit/rollback。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def mark_closed(self) -> None:
        """Mark as unusable before/when the underlying handle is closed."""
        self._closed = True

    def close(self) -> None:
        """Close once; idempotent so room shutdown can race with teardown."""
        self._closed = True
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> sqlite3.Connection:
        if is_transaction_active():
            return self._conn
        return self._conn.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool | None:
        if is_transaction_active():
            return False
        return self._conn.__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def get_connection() -> sqlite3.Connection:
    room_id = room_id_var.get()

    conns: Optional[Dict[str, sqlite3.Connection]] = getattr(_TLS, "conns", None)
    if conns is None:
        conns = {}
        _TLS.conns = conns

    conn = conns.get(room_id)
    if conn is not None and getattr(conn, "closed", False):
        # The room was stopped by another thread (or closed directly).  Never
        # hand out a dead connection: drop the stale cache entry and reconnect.
        conns.pop(room_id, None)
        _unregister_connection(room_id, conn)
        conn = None
    if conn is None:
        path = _get_db_path(room_id)
        raw_conn = sqlite3.connect(path, check_same_thread=False)
        raw_conn.row_factory = sqlite3.Row
        raw_conn.execute("PRAGMA journal_mode=WAL;")
        raw_conn.execute("PRAGMA busy_timeout=5000;")
        raw_conn.execute("PRAGMA foreign_keys = ON;")
        conn = _TransactionAwareConnection(raw_conn)
        conns[room_id] = conn
        _register_connection(room_id, conn)
    return conn


def _register_connection(room_id: str, conn: "_TransactionAwareConnection") -> None:
    with _CONN_REGISTRY_LOCK:
        bucket = _CONN_REGISTRY.get(room_id)
        if bucket is None:
            bucket = weakref.WeakValueDictionary()
            _CONN_REGISTRY[room_id] = bucket
        bucket[id(conn)] = conn


def _unregister_connection(room_id: str, conn: "_TransactionAwareConnection") -> None:
    with _CONN_REGISTRY_LOCK:
        bucket = _CONN_REGISTRY.get(room_id)
        if bucket is None:
            return
        if bucket.get(id(conn)) is conn:
            bucket.pop(id(conn), None)
        if not bucket:
            _CONN_REGISTRY.pop(room_id, None)


def close_connection(room_id: str) -> None:
    """Close this thread's connection for ``room_id`` (legacy behaviour).

    The registry entry is removed as well so ``close_room_connections`` and
    diagnostics never see a closed handle.  Connections opened by other
    threads are intentionally left alone; use :func:`close_room_connections`
    when stopping a whole room.
    """
    conns: Optional[Dict[str, sqlite3.Connection]] = getattr(_TLS, "conns", None)
    if conns is not None:
        conn = conns.pop(room_id, None)
        if conn is not None:
            _unregister_connection(room_id, conn)
            conn.mark_closed()
            conn.close()


def close_room_connections(room_id: str) -> int:
    """Close every live connection for ``room_id`` across all threads.

    Returns the number of connections closed.  Each closed wrapper is marked
    unusable and removed from the registry; worker threads that still hold it
    in their thread-local cache will transparently reconnect on their next
    ``get_connection`` call (never receiving the closed handle).  Safe to call
    repeatedly and from any thread, including when the room has no connection.
    """
    with _CONN_REGISTRY_LOCK:
        bucket = _CONN_REGISTRY.pop(room_id, None) or {}
        conns = list(bucket.values())

    # Drop this thread's fast-path alias too.  Other threads are handled by the
    # ``closed`` check in get_connection.
    tls_conns: Optional[Dict[str, sqlite3.Connection]] = getattr(_TLS, "conns", None)
    if tls_conns is not None:
        local = tls_conns.get(room_id)
        if local is not None and any(local is conn for conn in conns):
            tls_conns.pop(room_id, None)

    closed = 0
    for conn in conns:
        conn.mark_closed()
        conn.close()
        closed += 1
    return closed
