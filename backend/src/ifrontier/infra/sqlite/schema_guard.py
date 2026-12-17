"""Transaction-safe schema lifecycle helpers for room-local SQLite modules.

The room database is shared by several modules that own additive, lazily
migrated tables (attestations, news evidence, world facts, idempotency).  A
plain ``executescript`` is unsafe inside a caller transaction: Python's
``sqlite3`` commits any pending transaction before running the script, so a
later rollback cannot undo the caller's earlier writes.  The helpers here let
those modules:

* create tables/indexes statement-by-statement inside a real transaction
  (atomic: a failure rolls the whole DDL batch back);
* refuse to create missing tables inside an already-active caller transaction
  (``SchemaNotInitializedError``) instead of committing it;
* migrate missing indexes without ever committing a caller transaction;
* verify readiness through ``sqlite_master`` before trusting a positive cache;
* offer a pure read-only readiness probe that never issues DDL or commits.

Nothing here touches business tables, data or permissions.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Mapping, Sequence
from uuid import uuid4

from ifrontier.infra.sqlite.db import is_transaction_active


_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE
)
_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


class SchemaNotInitializedError(RuntimeError):
    """A module's room tables are missing where creating them is unsafe.

    Raised when a lazily initialised module is first used inside an active
    transaction (creating tables there would either commit the caller's
    transaction or be lost on rollback), or when a read-only path finds the
    module schema absent.  Callers must run ``schema.init_schema()`` or the
    module's explicit ``init_*_schema()`` entry point outside the transaction
    (room bootstrap / migration) and retry.
    """

    def __init__(
        self,
        module: str,
        missing: Sequence[str] = (),
        *,
        in_transaction: bool = False,
        migration: str = "init_schema()",
        readonly: bool = False,
    ) -> None:
        self.module = str(module)
        self.missing = tuple(str(name) for name in missing)
        self.in_transaction = bool(in_transaction)
        self.migration = str(migration)
        self.readonly = bool(readonly)
        missing_text = ", ".join(self.missing) if self.missing else "required tables"
        if in_transaction:
            message = (
                f"{self.module} schema is not initialized (missing: {missing_text}); "
                "refusing to create tables inside an active transaction because a schema "
                "script/commit would commit the caller's transaction. Call "
                f"{self.migration} outside the transaction (room bootstrap or explicit "
                "migration) and retry."
            )
        elif readonly:
            message = (
                f"{self.module} schema is not initialized (missing: {missing_text}); "
                "the read-only path does not create schema. Call "
                f"{self.migration} outside the read path (room bootstrap or explicit "
                "migration) and retry."
            )
        else:
            message = (
                f"{self.module} schema is not initialized (missing: {missing_text}); "
                f"call {self.migration} first."
            )
        super().__init__(message)


def in_transaction(conn: Any) -> bool:
    """True when a transaction is active, whether via ``db.transaction()`` or raw SQL."""
    return bool(is_transaction_active() or getattr(conn, "in_transaction", False))


def sqlite_master_names(conn: Any, kind: str) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = ?", (str(kind),)
    ).fetchall()
    return {str(row[0]) for row in rows}


def table_exists(conn: Any, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (str(table),)
    ).fetchone()
    return row is not None


def index_exists(conn: Any, index: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
        (str(index),),
    ).fetchone()
    return row is not None


def tables_exist(conn: Any, tables: Iterable[str]) -> bool:
    required = tuple(tables)
    if not required:
        return True
    existing = sqlite_master_names(conn, "table")
    return all(table in existing for table in required)


def missing_objects(
    conn: Any,
    tables: Sequence[str],
    indexes: Sequence[str] = (),
    *,
    index_dependencies: Mapping[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(missing_tables, missing_indexes)`` using ``sqlite_master``.

    ``index_dependencies`` maps a shared-table index to the table it needs
    (for example an event-log expression index depends on ``events``).  When
    that prerequisite table does not exist in the room, the index is not
    considered required and the read path keeps its scan fallback.
    """
    existing_tables = sqlite_master_names(conn, "table")
    existing_indexes = sqlite_master_names(conn, "index")
    deps = index_dependencies or {}
    missing_tables = [str(name) for name in tables if str(name) not in existing_tables]
    missing_indexes: list[str] = []
    for name in indexes:
        index_name = str(name)
        dependency = deps.get(index_name)
        if dependency and str(dependency) not in existing_tables:
            continue
        if index_name not in existing_indexes:
            missing_indexes.append(index_name)
    return missing_tables, missing_indexes


def schema_ready(
    conn: Any,
    tables: Sequence[str],
    indexes: Sequence[str] = (),
    *,
    index_dependencies: Mapping[str, str] | None = None,
) -> bool:
    """Pure readiness probe: true only when tables and applicable indexes exist."""
    missing_tables, missing_indexes = missing_objects(
        conn, tables, indexes, index_dependencies=index_dependencies
    )
    return not missing_tables and not missing_indexes


def declared_tables(script: str) -> tuple[str, ...]:
    names: list[str] = []
    for statement in split_sql_script(script):
        match = _TABLE_RE.search(statement)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return tuple(names)


def declared_indexes(script: str) -> tuple[str, ...]:
    names: list[str] = []
    for statement in split_sql_script(script):
        match = _INDEX_RE.search(statement)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return tuple(names)


def split_sql_script(script: str) -> tuple[str, ...]:
    """Split a schema script into complete SQL statements without executing it."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in script.splitlines(keepends=True):
        buffer.append(line)
        candidate = "".join(buffer)
        if sqlite3.complete_statement(candidate):
            text = candidate.strip()
            buffer = []
            if text:
                statements.append(text)
    tail = "".join(buffer).strip()
    if tail:
        statements.append(tail)
    return tuple(statements)


def split_table_index_statements(
    script: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split DDL into ``(CREATE TABLE statements, CREATE INDEX statements)``."""
    tables: list[str] = []
    indexes: list[str] = []
    for statement in split_sql_script(script):
        if _TABLE_RE.search(statement):
            tables.append(statement)
        elif _INDEX_RE.search(statement):
            indexes.append(statement)
    return tuple(tables), tuple(indexes)


@contextmanager
def atomic_ddl(conn: Any) -> Iterator[Any]:
    """Run DDL atomically, joining a caller transaction via a savepoint.

    Only a transaction opened here is committed here.  If the caller already
    has a transaction (via ``db.transaction()`` or raw ``BEGIN``), a savepoint
    is used: a failure rolls the DDL back without touching the caller's
    transaction, and a success is still governed by the caller's commit or
    rollback.  Never commits the caller's work.
    """
    if in_transaction(conn):
        name = f"sp_schema_{uuid4().hex[:12]}"
        conn.execute(f"SAVEPOINT {name}")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
                conn.execute(f"RELEASE SAVEPOINT {name}")
            except sqlite3.Error:
                pass
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {name}")
    else:
        # Acquire the write lock up front: DDL may be attempted while room
        # schedulers or HTTP writers are active, and a deferred read-to-write
        # upgrade would surface SQLITE_BUSY immediately instead of waiting.
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            conn.execute("COMMIT")


def execute_ddl_atomic(conn: Any, statements: Sequence[str]) -> None:
    """Execute statements in one atomic DDL transaction/savepoint."""
    if not statements:
        return
    with atomic_ddl(conn):
        for statement in statements:
            conn.execute(statement)


def execute_optional_indexes(
    conn: Any,
    statements: Mapping[str, str],
    names: Sequence[str],
    *,
    dependencies: Mapping[str, str] | None = None,
) -> list[str]:
    """Best-effort additive index migration.

    Missing indexes are created one by one; a statement that SQLite rejects
    (for example an old room without the shared ``events`` table) is skipped
    and the read path keeps its scan fallback.  All statements added outside a
    caller transaction are committed together at the end.  Inside a caller
    transaction they remain part of that transaction and are never committed
    here.  Returns the names of indexes that failed to create.
    """
    deps = dependencies or {}
    state_tables = sqlite_master_names(conn, "table")
    attempted: list[str] = []
    for name in names:
        dependency = deps.get(name)
        if dependency and dependency not in state_tables:
            continue
        statement = statements.get(name)
        if statement:
            attempted.append(name)
    if not attempted:
        return []

    failed: list[str] = []
    with atomic_ddl(conn):
        for name in attempted:
            try:
                conn.execute(statements[name])
            except sqlite3.Error:
                failed.append(name)
    return failed


class ReadyCache:
    """Thread-safe positive cache of connections whose schema was verified.

    Only connections for which ``sqlite_master`` confirmed every table and
    applicable index are added; connections that are inside a transaction at
    verification time (or were closed) are never cached, so a rollback can
    never leave a false "ready" hit behind.
    """

    def __init__(self) -> None:
        self._ready: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._lock = threading.Lock()

    def contains(self, conn: Any) -> bool:
        if getattr(conn, "closed", False):
            return False
        with self._lock:
            return conn in self._ready

    def add(self, conn: Any) -> None:
        if getattr(conn, "closed", False):
            return
        with self._lock:
            self._ready.add(conn)

    def discard(self, conn: Any) -> None:
        with self._lock:
            self._ready.discard(conn)

    def clear(self) -> None:
        with self._lock:
            self._ready = weakref.WeakSet()


__all__ = [
    "ReadyCache",
    "SchemaNotInitializedError",
    "atomic_ddl",
    "declared_indexes",
    "declared_tables",
    "execute_ddl_atomic",
    "execute_optional_indexes",
    "in_transaction",
    "index_exists",
    "missing_objects",
    "schema_ready",
    "split_sql_script",
    "split_table_index_statements",
    "sqlite_master_names",
    "table_exists",
    "tables_exist",
]
