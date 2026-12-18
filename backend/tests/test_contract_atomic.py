from __future__ import annotations

import shutil
import sys
import threading
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.contracts import get_contract, init_contracts_schema
from ifrontier.infra.sqlite.db import (
    close_connection,
    get_connection,
    room_id_var,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.contracts import ContractService
from db_isolation_support import assert_isolated_path


@pytest.fixture
def isolated_contract_db():
    """Each test uses its own SQLite room database under data/rooms/."""
    room = f"test_contract_atomic_{uuid4().hex}"
    token = room_id_var.set(room)
    conn = get_connection()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            owner_type TEXT NOT NULL,
            caste_id TEXT,
            cash REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            total_valuation REAL NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS positions (
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (account_id, symbol),
            FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            symbol TEXT NOT NULL,
            delta REAL NOT NULL,
            event_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        );
        """
    )
    conn.commit()
    init_contracts_schema()
    init_event_store_schema()
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)
        # P0.1: never delete under the real backend/data.  Derive the room
        # directory from the production path helper (which the conftest
        # redirects to the per-test temporary root) and assert that it really
        # lives inside that isolated root before removing it.
        data_dir = assert_isolated_path(
            Path(sqlite_db._get_db_path(room)).resolve().parent,
            label="contract_atomic room dir",
        )
        shutil.rmtree(data_dir, ignore_errors=True)


def _event_type_text(event: object) -> str:
    event_type = getattr(event, "event_type", "")
    return str(getattr(event_type, "value", event_type))


class _FailOnSettledEventStore(SqliteEventStore):
    def append(self, event: EventEnvelopeJson) -> None:
        if "settled" in _event_type_text(event).lower():
            raise RuntimeError("injected settled event failure")
        super().append(event)


def _new_service(store: SqliteEventStore | None = None) -> ContractService:
    service = ContractService(store if store is not None else SqliteEventStore())
    service._refresh_settlement_for_accounts = lambda account_ids: None
    return service


def _seed_accounts() -> None:
    create_account("user:alice", owner_type="user", initial_cash=1000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)


def _make_active_contract(service: ContractService, *, amount: float = 250.0) -> str:
    contract_id = service.create_contract(
        kind="CUSTOM",
        title="atomic settlement",
        terms={
            "transfers": [
                {
                    "from": "user:alice",
                    "to": "user:bob",
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": amount,
                }
            ]
        },
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        actor_id="user:alice",
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")
    assert get_contract(contract_id).status == "ACTIVE"
    return contract_id


def _contract_events(contract_id: str) -> list[tuple[str, str]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT event_type, payload_json FROM events WHERE contract_id = ?",
        (contract_id,),
    ).fetchall()
    return [(str(r["event_type"]), str(r["payload_json"])) for r in rows]


def _settlement_events(contract_id: str) -> list[tuple[str, str]]:
    return [
        (event_type, payload)
        for event_type, payload in _contract_events(contract_id)
        if "settled" in event_type.lower() or "defaulted" in event_type.lower()
    ]


def _ledger_rows() -> list[tuple[str, float]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT account_id, delta FROM ledger_entries ORDER BY account_id"
    ).fetchall()
    return [(str(r["account_id"]), float(r["delta"])) for r in rows]


def test_settle_event_failure_rolls_back_transfers_status_and_events(
    isolated_contract_db: str,
) -> None:
    _seed_accounts()
    contract_id = _make_active_contract(_new_service(), amount=250.0)
    events_before = _contract_events(contract_id)

    failing_service = _new_service(_FailOnSettledEventStore())
    with pytest.raises(RuntimeError, match="injected settled event failure"):
        failing_service.settle_contract(contract_id=contract_id, actor_id="user:alice")

    assert get_contract(contract_id).status == "ACTIVE"
    assert get_snapshot("user:alice").cash == pytest.approx(1000.0)
    assert get_snapshot("user:bob").cash == pytest.approx(0.0)
    assert _ledger_rows() == []
    assert _contract_events(contract_id) == events_before


def test_settle_inside_outer_transaction_rolls_back_with_outer_transaction(
    isolated_contract_db: str,
) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_contract(service, amount=250.0)
    events_before = _contract_events(contract_id)

    with pytest.raises(RuntimeError, match="outer rollback"):
        with transaction():
            service.settle_contract(contract_id=contract_id, actor_id="user:alice")
            assert get_snapshot("user:alice").cash == pytest.approx(750.0)
            assert get_snapshot("user:bob").cash == pytest.approx(250.0)
            assert _ledger_rows() == [("user:alice", -250.0), ("user:bob", 250.0)]
            assert len(_settlement_events(contract_id)) == 1
            raise RuntimeError("outer rollback")

    assert get_contract(contract_id).status == "ACTIVE"
    assert get_snapshot("user:alice").cash == pytest.approx(1000.0)
    assert get_snapshot("user:bob").cash == pytest.approx(0.0)
    assert _ledger_rows() == []
    assert _contract_events(contract_id) == events_before


def test_settle_failure_inside_outer_transaction_rolls_back_to_savepoint_only(
    isolated_contract_db: str,
) -> None:
    _seed_accounts()
    contract_id = _make_active_contract(_new_service(), amount=250.0)
    events_before = _contract_events(contract_id)
    failing_service = _new_service(_FailOnSettledEventStore())

    with transaction():
        conn = get_connection()
        conn.execute(
            "UPDATE contracts SET title = ? WHERE contract_id = ?",
            ("outer-marker", contract_id),
        )
        with pytest.raises(RuntimeError, match="injected settled event failure"):
            failing_service.settle_contract(contract_id=contract_id, actor_id="user:alice")

        # 仅 settle 的 savepoint 被回滚，外层事务及其已有修改仍然有效。
        assert get_contract(contract_id).title == "outer-marker"
        assert get_contract(contract_id).status == "ACTIVE"
        assert get_snapshot("user:alice").cash == pytest.approx(1000.0)
        assert get_snapshot("user:bob").cash == pytest.approx(0.0)
        assert _ledger_rows() == []
        assert _contract_events(contract_id) == events_before

    assert get_contract(contract_id).title == "outer-marker"
    assert get_contract(contract_id).status == "ACTIVE"
    assert get_snapshot("user:alice").cash == pytest.approx(1000.0)
    assert get_snapshot("user:bob").cash == pytest.approx(0.0)
    assert _ledger_rows() == []
    assert _contract_events(contract_id) == events_before


def test_repeated_settle_is_idempotent_and_transfers_once(
    isolated_contract_db: str,
) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_contract(service, amount=250.0)

    service.settle_contract(contract_id=contract_id, actor_id="user:alice")
    events_after_first = _contract_events(contract_id)

    service.settle_contract(contract_id=contract_id, actor_id="user:alice")

    assert get_contract(contract_id).status == "SETTLED"
    assert get_snapshot("user:alice").cash == pytest.approx(750.0)
    assert get_snapshot("user:bob").cash == pytest.approx(250.0)
    assert _ledger_rows() == [("user:alice", -250.0), ("user:bob", 250.0)]
    assert len(_settlement_events(contract_id)) == 1
    assert _contract_events(contract_id) == events_after_first


def test_concurrent_settle_transfers_once_and_emits_single_settlement(
    isolated_contract_db: str,
) -> None:
    _seed_accounts()
    contract_id = _make_active_contract(_new_service(), amount=250.0)
    room = isolated_contract_db
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]

    def worker(index: int) -> None:
        room_id_var.set(room)
        try:
            local_service = _new_service()
            barrier.wait(timeout=10)
            local_service.settle_contract(contract_id=contract_id, actor_id="user:alice")
            results[index] = "ok"
        except Exception as exc:  # pragma: no cover - asserted below
            results[index] = exc
        finally:
            close_connection(room)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert results == ["ok", "ok"], results
    assert get_contract(contract_id).status == "SETTLED"
    assert get_snapshot("user:alice").cash == pytest.approx(750.0)
    assert get_snapshot("user:bob").cash == pytest.approx(250.0)
    assert _ledger_rows() == [("user:alice", -250.0), ("user:bob", 250.0)]
    assert len(_settlement_events(contract_id)) == 1
