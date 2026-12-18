"""P0.2: transaction state must track the real SQLite connection state.

``db.transaction()`` previously set the ``_transaction_active`` contextvar
before ``BEGIN IMMEDIATE`` and only reset it around the body, so a failed lock
acquisition left the context claiming an active transaction while the
connection had no transaction.  These tests reproduce that state mismatch and
pin the surrounding contract: retry after lock failure, rollback on body
error, nested transaction/savepoints, commit/rollback failures, and
multi-room/concurrent writes.

Every database lives under ``tmp_path`` (patched ``_get_db_path``);
``backend/data`` is never touched.
"""

from __future__ import annotations

import contextlib
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.infra.sqlite.db import (  # noqa: E402
    close_room_connections,
    get_connection,
    is_transaction_active,
    room_id_var,
    savepoint,
    transaction,
)


@contextlib.contextmanager
def _room(room: str) -> Iterator[None]:
    token = room_id_var.set(room)
    try:
        yield
    finally:
        room_id_var.reset(token)


@pytest.fixture
def tx_db(tmp_path, monkeypatch):
    """Two room names mapped to one temp SQLite file, with a probe table."""

    db_path = tmp_path / "tx.db"
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: db_path)
    rooms = ("tx-room-a", "tx-room-b", "tx-room-c")
    with _room(rooms[0]):
        conn = get_connection()
        conn.execute("CREATE TABLE IF NOT EXISTS tx_probe (id INTEGER PRIMARY KEY AUTOINCREMENT, val TEXT)")
        conn.commit()
    try:
        yield rooms, db_path
    finally:
        for room in rooms:
            close_room_connections(room)


def _values(room: str) -> list[str]:
    with _room(room):
        conn = get_connection()
        return [str(r["val"]) for r in conn.execute("SELECT val FROM tx_probe ORDER BY id").fetchall()]


def _assert_idle(room: str) -> None:
    """Contextvar and the cached real connection agree that no txn is open."""

    assert is_transaction_active() is False
    with _room(room):
        conn = get_connection()
        assert getattr(conn, "in_transaction", False) is False
        assert conn.closed is False


def test_lock_acquisition_failure_resets_state_and_retry_succeeds(tx_db) -> None:
    (room_a, room_b, _room_c), db_path = tx_db

    # Another connection holds the write lock (raw BEGIN, outside this context).
    with _room(room_a):
        holder = get_connection()
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("INSERT INTO tx_probe (val) VALUES ('holder')")

    with _room(room_b):
        contender = get_connection()
        contender.execute("PRAGMA busy_timeout = 40")
        with pytest.raises(sqlite_db.sqlite3.OperationalError, match="locked"):
            with transaction():
                contender.execute("INSERT INTO tx_probe (val) VALUES ('should-not-commit')")

        # The regression: this used to be True with connection.in_transaction
        # == False, poisoning every later DB call in the same context.
        assert is_transaction_active() is False
        assert getattr(contender, "in_transaction", False) is False

        # Release the holder, then retry in the *same execution context*.
        with _room(room_a):
            holder.rollback()
        with transaction() as conn:
            conn.execute("INSERT INTO tx_probe (val) VALUES ('retry')")
        assert is_transaction_active() is False
        assert getattr(contender, "in_transaction", False) is False

    assert _values(room_a) == ["retry"]


def test_body_exception_rolls_back_and_leaves_context_usable(tx_db) -> None:
    (room, _b, _c), _path = tx_db
    with _room(room):
        with pytest.raises(ValueError, match="boom"):
            with transaction() as conn:
                conn.execute("INSERT INTO tx_probe (val) VALUES ('rolled-back')")
                raise ValueError("boom")
        _assert_idle(room)
        with transaction() as conn:
            conn.execute("INSERT INTO tx_probe (val) VALUES ('ok')")
        _assert_idle(room)
    assert _values(room) == ["ok"]


def test_nested_transaction_and_savepoint_rollback_independently(tx_db) -> None:
    (room, _b, _c), _path = tx_db
    with _room(room):
        with transaction() as conn:
            conn.execute("INSERT INTO tx_probe (val) VALUES ('outer-kept')")
            # Nested transaction() is scoped to a savepoint in the same context.
            with pytest.raises(RuntimeError, match="inner"):
                with transaction() as inner:
                    inner.execute("INSERT INTO tx_probe (val) VALUES ('inner-rolled-back')")
                    raise RuntimeError("inner")
            assert is_transaction_active() is True
            # Explicit savepoint behaves the same.
            with pytest.raises(RuntimeError, match="sp"):
                with savepoint(conn) as sp:
                    sp.execute("INSERT INTO tx_probe (val) VALUES ('sp-rolled-back')")
                    raise RuntimeError("sp")
            assert is_transaction_active() is True
            with savepoint(conn) as sp:
                sp.execute("INSERT INTO tx_probe (val) VALUES ('sp-kept')")
            with transaction() as inner_ok:
                inner_ok.execute("INSERT INTO tx_probe (val) VALUES ('inner-kept')")
        _assert_idle(room)
    assert _values(room) == ["outer-kept", "sp-kept", "inner-kept"]


def test_commit_exception_rolls_back_resets_state_and_can_retry(tx_db) -> None:
    (room, _b, _c), _path = tx_db
    with _room(room):
        conn = get_connection()
        real_commit = conn.commit

        def broken_commit() -> None:
            raise RuntimeError("commit failed")

        conn.commit = broken_commit  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError, match="commit failed"):
                with transaction() as tx:
                    tx.execute("INSERT INTO tx_probe (val) VALUES ('commit-failed')")
            assert is_transaction_active() is False
            # rollback ran after the failed commit; no hidden open transaction
            assert getattr(conn, "in_transaction", False) is False
        finally:
            conn.commit = real_commit  # type: ignore[method-assign]

        with transaction() as tx:
            tx.execute("INSERT INTO tx_probe (val) VALUES ('after-commit-failure')")
        _assert_idle(room)
        assert _values(room) == ["after-commit-failure"]


def test_rollback_exception_marks_connection_closed_and_reconnects(tx_db) -> None:
    (room, _b, _c), _path = tx_db
    with _room(room):
        conn = get_connection()

        def broken_rollback() -> None:
            raise RuntimeError("rollback failed")

        conn.rollback = broken_rollback  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="body failed"):
            with transaction() as tx:
                tx.execute("INSERT INTO tx_probe (val) VALUES ('rollback-failed')")
                raise ValueError("body failed")
        assert is_transaction_active() is False
        # The broken wrapper is closed and can never masquerade as idle.
        assert conn.closed is True

        # Same context gets a fresh connection and can continue normally.
        fresh = get_connection()
        assert fresh is not conn and fresh.closed is False
        assert getattr(fresh, "in_transaction", False) is False
        with transaction() as tx:
            tx.execute("INSERT INTO tx_probe (val) VALUES ('fresh')")
        assert _values(room) == ["fresh"]


def test_two_rooms_and_concurrent_same_room_writes_serialize_cleanly(tx_db, tmp_path) -> None:
    (room_a, room_b, _c), _path = tx_db
    # Room B gets its own database file, proving no cross-room interference.
    other_path = tmp_path / "other.db"
    original = sqlite_db._get_db_path
    sqlite_db._get_db_path = lambda rid: other_path if rid == room_b else original(rid)
    try:
        with _room(room_b):
            conn = get_connection()
            conn.execute("CREATE TABLE IF NOT EXISTS b_probe (id INTEGER PRIMARY KEY, val TEXT)")
            conn.commit()

        errors: list[BaseException] = []
        barrier = threading.Barrier(4)

        def writer(room: str, label: str, table: str) -> None:
            try:
                barrier.wait(timeout=5)
                for i in range(5):
                    with _room(room):
                        with transaction() as conn:
                            conn.execute(f"INSERT INTO {table} (val) VALUES (?)", (f"{label}-{i}",))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(room_a, "a1", "tx_probe")),
            threading.Thread(target=writer, args=(room_a, "a2", "tx_probe")),
            threading.Thread(target=writer, args=(room_b, "b1", "b_probe")),
            threading.Thread(target=writer, args=(room_b, "b2", "b_probe")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        assert all(not t.is_alive() for t in threads), "concurrent writers deadlocked"
        assert not errors, f"concurrent writers failed: {errors!r}"

        a_rows = _values(room_a)
        with _room(room_b):
            b_rows = [str(r["val"]) for r in get_connection().execute("SELECT val FROM b_probe ORDER BY id")]
        assert len(a_rows) == 10 and sorted(a_rows)[0].startswith("a")
        assert len(b_rows) == 10 and all(v.startswith("b") for v in b_rows)
        assert is_transaction_active() is False
    finally:
        sqlite_db._get_db_path = original
        close_room_connections(room_b)
