"""Room write concurrency: explicit transactions must not deadlock on lock upgrades.

Production rooms run the contract/news schedulers in worker threads while HTTP
handlers (for example ``POST /information/evidence/packs``) write information
state in the same SQLite room database.  A deferred ``BEGIN`` that reads and
then writes fails immediately with ``database is locked`` when another
connection commits in between, because SQLite cannot wait on a read-to-write
upgrade (``busy_timeout`` does not apply).  Room transactions therefore acquire
the write lock up front (``BEGIN IMMEDIATE``) so writers serialize through the
configured busy timeout instead of failing.

The first test is a deterministic two-thread reproducer for that production
failure: A reads inside its transaction, B writes and commits while A is still
open, then A writes.  It fails with the old deferred transaction and passes
once A takes the write lock at BEGIN.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_room_connections, transaction  # noqa: E402


def test_read_then_write_transaction_serializes_with_concurrent_writer(
    tmp_path, monkeypatch,
) -> None:
    room = "write-lock-room"
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")

    token = sqlite_db.room_id_var.set(room)
    try:
        conn = sqlite_db.get_connection()
        conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY AUTOINCREMENT, who TEXT)")
        conn.commit()
        conn.execute("INSERT INTO probe (who) VALUES ('seed')")
        conn.commit()
        # Release the main thread's cache so each worker owns a connection.
        sqlite_db.close_connection(room)
    finally:
        sqlite_db.room_id_var.reset(token)

    a_read = threading.Event()
    errors: list[BaseException] = []
    done = threading.Event()

    def writer_a() -> None:
        sqlite_db.room_id_var.set(room)
        try:
            with transaction() as tx:
                # Read first: with a deferred BEGIN this opens a read snapshot and
                # a later write upgrade cannot wait for another writer.
                tx.execute("SELECT COUNT(*) FROM probe").fetchone()
                a_read.set()
                time.sleep(0.35)
                tx.execute("INSERT INTO probe (who) VALUES ('a')")
        except BaseException as exc:  # noqa: BLE001 - surfaced in the main thread
            errors.append(exc)

    def writer_b() -> None:
        sqlite_db.room_id_var.set(room)
        try:
            if not a_read.wait(timeout=3):
                raise AssertionError("writer A did not reach its read")
            # B must wait for A (IMMEDIATE) rather than sneaking a commit in
            # between A's read and write.
            with transaction() as tx:
                tx.execute("INSERT INTO probe (who) VALUES ('b')")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    threads = [
        threading.Thread(target=writer_a, name="room-writer-a"),
        threading.Thread(target=writer_b, name="room-writer-b"),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)
    assert all(not thread.is_alive() for thread in threads), "writers deadlocked"
    assert done.is_set()
    assert not errors, f"concurrent room writers failed: {errors!r}"

    token = sqlite_db.room_id_var.set(room)
    try:
        rows = sqlite_db.get_connection().execute(
            "SELECT who FROM probe ORDER BY id"
        ).fetchall()
        assert [row["who"] for row in rows] == ["seed", "a", "b"]
    finally:
        sqlite_db.room_id_var.reset(token)
        close_room_connections(room)
