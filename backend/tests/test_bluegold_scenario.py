"""Blue-gold fixed-seed scenario at the service layer (branch B: backup slot survives).

All amounts are credits, 1 unit in the paper scenario = 10,000 credits.
The fixture keeps project funds in dedicated accounts and gives each role a
separate, small personal account that signs contracts but is never part of the
project money flow.  The current model cannot represent a project account
separately from a player account: after closing the project accounts fall below
the global bankruptcy threshold, so treating them as the signer identity would
freeze the project.  Shipping-slot credentials are not modelled yet; this test
only covers the money and contract path that exists today.
"""
from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.contracts import get_contract, init_contracts_schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.contracts import ContractService


SCENARIO_SEED = 20261215
BLUEGOLD = "project:bluegold"
BANK = "project:bank"
LOGISTICS = "project:logistics"
BROKER = "project:broker"
SELLER = "external:seller"
REPAYMENT = "external:repayment"

INITIAL = {
    BLUEGOLD: 620_000.0,
    BANK: 220_000.0,
    LOGISTICS: 0.0,
    BROKER: 100_000.0,
    SELLER: 0.0,
    REPAYMENT: 880_000.0,
}
PROJECT_ACCOUNTS = (BLUEGOLD, BANK, LOGISTICS, BROKER)

# Contract signer identities (personal accounts, outside the project budget).
BLUEGOLD_ACTOR = "user:bluegold"
BANK_ACTOR = "user:bank"
LOGISTICS_ACTOR = "user:logistics"
BROKER_ACTOR = "user:broker"
SELLER_ACTOR = "user:seller"
REPAYMENT_ACTOR = "user:repay"
ACTOR_INITIAL = 10_000.0
ACTORS = (
    BLUEGOLD_ACTOR,
    BANK_ACTOR,
    LOGISTICS_ACTOR,
    BROKER_ACTOR,
    SELLER_ACTOR,
    REPAYMENT_ACTOR,
)


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    room = f"bluegold-{uuid4().hex}"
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
    for account_id, cash in INITIAL.items():
        create_account(account_id, owner_type="user", initial_cash=cash)
    for actor_id in ACTORS:
        create_account(actor_id, owner_type="user", initial_cash=ACTOR_INITIAL)
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _cash(account_id: str) -> float:
    return get_snapshot(account_id).cash


def _project_sum() -> float:
    return sum(_cash(account_id) for account_id in PROJECT_ACCOUNTS)


def _ledger_sum(account_id: str) -> float:
    row = get_connection().execute(
        "SELECT COALESCE(SUM(delta), 0) AS total FROM ledger_entries WHERE account_id = ?",
        (account_id,),
    ).fetchone()
    return float(row["total"])


def _closing_contract(service: ContractService, *, title: str = "bluegold closing") -> str:
    # r_loan only fires when bank + buyer can cover seller + both success fees.
    # After it fires, r_settle checks that the buyer now holds the full price.
    terms = {
        "rules": [
            {
                "rule_id": "r_loan",
                "schedule": {"type": "once"},
                "condition": {
                    "op": ">=",
                    "left": {
                        "op": "add",
                        "args": [
                            {"var": f"cash:{BLUEGOLD}"},
                            {"var": f"cash:{BANK}"},
                        ],
                    },
                    "right": 830_000.0,
                },
                "actions": {
                    "transfers": [
                        {
                            "from": BANK,
                            "to": BLUEGOLD,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 180_000.0,
                        }
                    ]
                },
            },
            {
                "rule_id": "r_settle",
                "schedule": {"type": "once"},
                "condition": {
                    "op": ">=",
                    "left": {"var": f"cash:{BLUEGOLD}"},
                    "right": 800_000.0,
                },
                "actions": {
                    "transfers": [
                        {
                            "from": BLUEGOLD,
                            "to": SELLER,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 800_000.0,
                        },
                        {
                            "from": BANK,
                            "to": LOGISTICS,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 20_000.0,
                        },
                        {
                            "from": BANK,
                            "to": BROKER,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 10_000.0,
                        },
                    ]
                },
            },
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title=title,
        terms=terms,
        parties=[BLUEGOLD_ACTOR, BANK_ACTOR, LOGISTICS_ACTOR, BROKER_ACTOR, SELLER_ACTOR],
        required_signers=[
            BLUEGOLD_ACTOR,
            BANK_ACTOR,
            LOGISTICS_ACTOR,
            BROKER_ACTOR,
            SELLER_ACTOR,
        ],
        actor_id=BANK_ACTOR,
    )
    for signer in (BLUEGOLD_ACTOR, BANK_ACTOR, LOGISTICS_ACTOR, BROKER_ACTOR, SELLER_ACTOR):
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id=BANK_ACTOR)
    return contract_id


def _repayment_contract(service: ContractService) -> str:
    terms = {
        "rules": [
            {
                "rule_id": "r_inflow",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": REPAYMENT,
                            "to": BLUEGOLD,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 880_000.0,
                        }
                    ]
                },
            },
            {
                "rule_id": "r_repay",
                "schedule": {"type": "once"},
                "condition": {
                    "op": ">=",
                    "left": {"var": f"cash:{BLUEGOLD}"},
                    "right": 200_000.0,
                },
                "actions": {
                    "transfers": [
                        {
                            "from": BLUEGOLD,
                            "to": BANK,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 200_000.0,
                        }
                    ]
                },
            },
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="bluegold next-day repayment",
        terms=terms,
        # The external repayment account is the payer of r_inflow and must
        # sign as its own controller; the personal actor stays a party.
        parties=[REPAYMENT_ACTOR, BLUEGOLD_ACTOR, BANK_ACTOR, REPAYMENT],
        required_signers=[REPAYMENT_ACTOR, BLUEGOLD_ACTOR, BANK_ACTOR, REPAYMENT],
        actor_id=BANK_ACTOR,
    )
    for signer in (REPAYMENT_ACTOR, BLUEGOLD_ACTOR, BANK_ACTOR, REPAYMENT):
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id=BANK_ACTOR)
    return contract_id


def test_bluegold_branch_b_fixed_seed_money_flow(isolated_db: str) -> None:
    service = _service()
    closing = _closing_contract(service)

    service.run_rules(contract_id=closing, actor_id=BANK_ACTOR)

    assert _cash(BLUEGOLD) == pytest.approx(0.0)
    assert _cash(BANK) == pytest.approx(10_000.0)
    assert _cash(LOGISTICS) == pytest.approx(20_000.0)
    assert _cash(BROKER) == pytest.approx(110_000.0)
    assert _cash(SELLER) == pytest.approx(800_000.0)
    assert _project_sum() == pytest.approx(140_000.0)
    assert get_contract(closing).status == "SETTLED"
    assert get_contract(closing).rule_state["r_loan"]["runs"] == 1
    assert get_contract(closing).rule_state["r_settle"]["runs"] == 1

    # A retried / concurrent trigger cannot deliver or pay twice.
    service.run_rules(contract_id=closing, actor_id=BANK_ACTOR)
    assert _project_sum() == pytest.approx(140_000.0)
    assert _cash(SELLER) == pytest.approx(800_000.0)

    repayment = _repayment_contract(service)
    service.run_rules(contract_id=repayment, actor_id=BANK_ACTOR)

    assert _cash(BLUEGOLD) == pytest.approx(680_000.0)
    assert _cash(BANK) == pytest.approx(210_000.0)
    assert _cash(LOGISTICS) == pytest.approx(20_000.0)
    assert _cash(BROKER) == pytest.approx(110_000.0)
    assert _cash(SELLER) == pytest.approx(800_000.0)
    assert _cash(REPAYMENT) == pytest.approx(0.0)
    assert _project_sum() == pytest.approx(1_020_000.0)

    # Paper scenario increments: +6, -1, +2, +1 (10k credits each).
    assert _cash(BLUEGOLD) - INITIAL[BLUEGOLD] == pytest.approx(60_000.0)
    assert _cash(BANK) - INITIAL[BANK] == pytest.approx(-10_000.0)
    assert _cash(LOGISTICS) - INITIAL[LOGISTICS] == pytest.approx(20_000.0)
    assert _cash(BROKER) - INITIAL[BROKER] == pytest.approx(10_000.0)

    # Every account's cash change is backed by ledger entries, and the total
    # across all accounts is conserved (the external repayment is modelled).
    for account_id in INITIAL:
        assert _ledger_sum(account_id) == pytest.approx(
            _cash(account_id) - INITIAL[account_id]
        )
    assert sum(_ledger_sum(account_id) for account_id in INITIAL) == pytest.approx(0.0)
    assert sum(_cash(account_id) for account_id in INITIAL) == pytest.approx(
        sum(INITIAL.values())
    )


def test_bluegold_insufficient_funds_leave_no_ghost_loan(isolated_db: str) -> None:
    # A clone of the fixture with only 500k on the buyer side cannot close.
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE accounts SET cash = ? WHERE account_id = ?", (500_000.0, BLUEGOLD)
        )
    service = _service()
    closing = _closing_contract(service)

    service.run_rules(contract_id=closing, actor_id=BANK_ACTOR)

    assert _cash(BLUEGOLD) == pytest.approx(500_000.0)
    assert _cash(BANK) == pytest.approx(220_000.0)
    assert _cash(SELLER) == pytest.approx(0.0)
    assert _cash(LOGISTICS) == pytest.approx(0.0)
    assert _cash(BROKER) == pytest.approx(100_000.0)
    assert get_contract(closing).status == "ACTIVE"
    assert get_contract(closing).rule_state == {}
    for account_id in INITIAL:
        assert _ledger_sum(account_id) == pytest.approx(0.0)


def test_bluegold_half_signed_contract_cannot_execute(isolated_db: str) -> None:
    service = _service()
    terms = {
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": BANK,
                            "to": BLUEGOLD,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 180_000.0,
                        }
                    ]
                },
            }
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="half signed",
        terms=terms,
        parties=[BANK_ACTOR, BLUEGOLD_ACTOR],
        required_signers=[BANK_ACTOR, BLUEGOLD_ACTOR],
        actor_id=BANK_ACTOR,
    )
    service.sign_contract(contract_id=contract_id, signer=BANK_ACTOR)

    with pytest.raises(ValueError, match="not active"):
        service.run_rules(contract_id=contract_id, actor_id=BANK_ACTOR)

    assert _cash(BANK) == pytest.approx(220_000.0)
    assert _cash(BLUEGOLD) == pytest.approx(620_000.0)
    assert get_contract(contract_id).status == "DRAFT"
    assert get_contract(contract_id).rule_state == {}
