from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.contracts import (
    get_contract,
    init_contracts_schema,
    list_contracts_with_rules,
    mark_contracts_scheduled,
)
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.rule_scheduler import ContractRuleScheduler


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    room = f"rule-fair-{uuid4().hex}"
    token = room_id_var.set(room)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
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
            PRIMARY KEY (account_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            symbol TEXT NOT NULL,
            delta REAL NOT NULL,
            event_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    init_contracts_schema()
    init_event_store_schema()
    create_account("user:alice", owner_type="user", initial_cash=100_000.0)
    create_account("user:bob", owner_type="user", initial_cash=10_000.0)
    create_account("user:carol", owner_type="user", initial_cash=10_000.0)
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _terms(quantity: float, to: str = "user:bob") -> dict:
    return {
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": "user:alice",
                            "to": to,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": quantity,
                        }
                    ]
                },
            }
        ]
    }


def _insert_contract(
    contract_id: str,
    *,
    mode: str = "SCHEDULED",
    terms: dict | None = None,
    updated_at: str = "2026-01-01T00:00:00+00:00",
) -> None:
    conn = get_connection()
    policy = {"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": mode}}
    with conn:
        conn.execute(
            """
            INSERT INTO contracts(
                contract_id, kind, title, terms_json, status, created_at, updated_at,
                parties_json, required_signers_json, participation_mode, has_rules,
                trigger_policy_json, rule_state_json, signed_parties_json, invited_parties_json
            ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 'ALL_SIGNERS', 1, ?, ?, ?, ?)
            """,
            (
                contract_id,
                "RULES",
                contract_id,
                json.dumps(terms if terms is not None else {}, ensure_ascii=False),
                updated_at,
                updated_at,
                json.dumps(["user:alice", "user:bob"]),
                json.dumps(["user:alice", "user:bob"]),
                json.dumps(policy),
                "{}",
                json.dumps(["user:alice", "user:bob"]),
                "[]",
            ),
        )


@pytest.mark.parametrize("manual_count", [1, 50, 51, 150])
def test_scheduled_mode_filter_happens_before_limit(isolated_db: str, manual_count: int) -> None:
    for index in range(manual_count):
        _insert_contract(
            f"manual-{index:04d}",
            mode="MANUAL",
            updated_at="2099-01-01T00:00:00+00:00",
        )
    _insert_contract("zz-scheduled", mode="SCHEDULED", updated_at="2000-01-01T00:00:00+00:00")

    rows = list_contracts_with_rules(limit=50)
    ids = [row.contract_id for row in rows]

    assert "zz-scheduled" in ids
    assert all(not cid.startswith("manual-") for cid in ids)


def test_round_robin_cursor_visits_every_scheduled_contract(isolated_db: str) -> None:
    for index in range(5):
        _insert_contract(f"c{index}", mode="SCHEDULED")

    seen: list[str] = []
    for _ in range(3):
        ids = [row.contract_id for row in list_contracts_with_rules(limit=2)]
        seen.extend(ids)
        mark_contracts_scheduled(ids)

    assert set(seen) == {"c0", "c1", "c2", "c3", "c4"}


def test_failing_contract_is_rotated_and_does_not_starve_others(isolated_db: str) -> None:
    for index in range(3):
        _insert_contract(f"c{index}", mode="SCHEDULED")

    class _FailingService:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def run_rules(self, *, contract_id: str, actor_id: str) -> None:
            self.calls.append(contract_id)
            if contract_id == "c0":
                raise RuntimeError("bad contract")

    service = _FailingService()
    scheduler = ContractRuleScheduler(
        contract_service=service,  # type: ignore[arg-type]
        batch_size=2,
        max_concurrency=5,
    )

    async def run_rounds() -> None:
        sem = asyncio.Semaphore(1)
        for _ in range(3):
            ids = scheduler._fetch_active_contracts_with_rules(limit=2)
            await scheduler._run_batch(ids, sem)

    asyncio.run(run_rounds())

    assert set(service.calls) == {"c0", "c1", "c2"}
    assert service.calls.count("c0") >= 1
    assert scheduler.last_tick_stats["candidates"] == 2
    assert scheduler.last_tick_stats["failed"] >= 0


def test_scheduled_tick_skips_no_op_events_while_manual_trigger_keeps_reason(
    isolated_db: str,
) -> None:
    service = ContractService(SqliteEventStore())
    terms = _terms(100.0)
    terms["rules"][0]["schedule"] = {
        "type": "interval",
        "interval_seconds": 3600,
        "max_runs": 2,
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="noisy tick",
        terms=terms,
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        actor_id="user:alice",
        trigger_policy={
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL_OR_SCHEDULED"}
        },
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")

    def _rule_event_count() -> int:
        row = get_connection().execute(
            "SELECT COUNT(*) AS n FROM events WHERE contract_id = ? AND lower(event_type) LIKE '%rule_executed%'",
            (contract_id,),
        ).fetchone()
        return int(row["n"])

    with trusted_system_execution():
        service.run_rules(contract_id=contract_id, actor_id="system:tick")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert _rule_event_count() == 1

    # A second scheduler tick is not due: no payment and no history growth.
    with trusted_system_execution():
        service.run_rules(contract_id=contract_id, actor_id="system:tick")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert _rule_event_count() == 1

    # A player explicitly asking again still gets a readable rejection record.
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert _rule_event_count() == 2


def test_two_contracts_contending_for_same_cash_have_stable_winner(isolated_db: str) -> None:
    with get_connection() as conn:
        conn.execute("UPDATE accounts SET cash = 100 WHERE account_id = 'user:alice'")
    _insert_contract("c1", terms=_terms(80.0, to="user:bob"))
    _insert_contract("c2", terms=_terms(80.0, to="user:carol"))

    scheduler = ContractRuleScheduler(
        contract_service=ContractService(SqliteEventStore()),
        batch_size=50,
        max_concurrency=5,
    )

    async def tick() -> None:
        ids = scheduler._fetch_active_contracts_with_rules(limit=50)
        await scheduler._run_batch(ids, asyncio.Semaphore(1))

    asyncio.run(tick())

    assert get_snapshot("user:alice").cash == pytest.approx(0.0)
    assert get_snapshot("user:bob").cash == pytest.approx(10_080.0)
    assert get_snapshot("user:carol").cash == pytest.approx(10_020.0)
    assert get_contract("c1").status == "SETTLED"
    assert get_contract("c2").status == "DEFAULTED"
    assert scheduler.last_tick_stats["completed"] == 2

    # Both contracts are terminal now; another tick cannot pay again.
    asyncio.run(tick())
    assert get_snapshot("user:bob").cash == pytest.approx(10_080.0)
    assert get_snapshot("user:carol").cash == pytest.approx(10_020.0)
