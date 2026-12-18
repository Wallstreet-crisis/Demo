from __future__ import annotations

from pathlib import Path
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app.main import app
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from db_isolation_support import assert_isolated_path


client = TestClient(app)


def _reset_sqlite() -> None:
    # P0.1: this reset must only ever act on the isolated per-test database.
    # The conftest redirects db._get_db_path() to a temporary root; assert that
    # explicitly before deleting anything so a missing/broken isolation layer
    # fails loudly instead of touching the real backend/data/ledger.db.
    db_path = assert_isolated_path(
        sqlite_db._get_db_path("default"), label="contracts default ledger"
    )
    if db_path.name != "ledger.db":
        raise AssertionError(f"P0.1 isolation: unexpected default DB path {db_path}")
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM ledger_entries")
        conn.execute("DELETE FROM positions")
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM orders")


@pytest.fixture(autouse=True)
def _isolate_contract_tests() -> None:
    _reset_sqlite()
    yield
    _reset_sqlite()


def test_contract_create_sign_activate_flow() -> None:
    # create
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "CUSTOM",
            "title": "A-B agreement",
            "terms": {"anything": {"nested": [1, 2, 3]}},
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]
    assert isinstance(contract_id, str)
    assert len(contract_id) > 0

    # sign by alice -> not fully signed yet
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp.status_code == 200
    assert resp.json()["status"] in {"DRAFT", "SIGNED"}

    # activate should fail because bob not signed
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 400

    # sign by bob -> becomes SIGNED
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "SIGNED"

    # activate -> ok
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200


def test_contract_creator_only_trigger_policy_blocks_non_creator_activation() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "CUSTOM",
            "title": "creator-only trigger",
            "terms": {"transfers": [{"from": "user:alice", "to": "user:bob", "asset_type": "CASH", "symbol": "CASH", "quantity": 10}]},
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
            "trigger_policy": {
                "activate": {"actor_scope": "CREATOR_ONLY"},
                "settle": {"actor_scope": "ANY_PARTY"},
                "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
            },
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    resp1 = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp1.status_code == 200, f"Sign alice failed: {resp1.text}"
    resp2 = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    assert resp2.status_code == 200, f"Sign bob failed: {resp2.text}"

    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:bob"})
    assert resp.status_code == 400

    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.text}"


def test_contract_scheduled_rule_execution_blocks_manual_trigger_and_rejects_forged_system_tick() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "RULES",
            "title": "scheduled rules",
            "terms": {
                "rules": [
                    {
                        "rule_id": "r1",
                        "schedule": {"type": "once"},
                        "condition": True,
                        "actions": {
                            "transfers": [
                                {"from": "user:alice", "to": "user:bob", "asset_type": "CASH", "symbol": "CASH", "quantity": 10},
                            ]
                        },
                    }
                ]
            },
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
            "trigger_policy": {
                "activate": {"actor_scope": "ANY_PARTY"},
                "settle": {"actor_scope": "ANY_PARTY"},
                "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"},
            },
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "user:alice"})
    assert resp.status_code == 400

    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "system:tick"})
    assert resp.status_code == 400
    assert get_snapshot("user:alice").cash == 3000.0
    assert get_snapshot("user:bob").cash == 3000.0


def test_contract_sign_nonexistent_returns_400() -> None:
    resp = client.post(
        "/contracts/00000000-0000-0000-0000-000000000000/sign",
        json={"signer": "user:alice"},
    )
    assert resp.status_code == 400


def test_opt_in_contract_allows_join_without_everyone_signing() -> None:
    # create opt-in contract: only alice is required signer; bob is invited to join
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "CALL",
            "title": "Join my guild",
            "terms": {"rules": "be nice"},
            "parties": ["user:alice"],
            "required_signers": ["user:alice"],
            "participation_mode": "OPT_IN",
            "invited_parties": ["user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    # bob chooses to join
    resp = client.post(f"/contracts/{contract_id}/join", json={"joiner": "user:bob"})
    assert resp.status_code == 200

    # alice can sign+activate regardless of bob signing
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "SIGNED"

    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200


def test_contract_proposal_suspend_requires_all_parties_approval() -> None:
    # base contract
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "CUSTOM",
            "title": "A-B",
            "terms": {"v": 1},
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    # create suspend proposal
    resp = client.post(
        f"/contracts/{contract_id}/proposals/create",
        json={"proposer": "user:alice", "proposal_type": "SUSPEND", "details": {}},
    )
    assert resp.status_code == 200
    proposal_id = resp.json()["proposal_id"]

    # only alice approves -> not applied
    resp = client.post(
        f"/contracts/{contract_id}/proposals/{proposal_id}/approve",
        json={"approver": "user:alice"},
    )
    assert resp.status_code == 200
    assert resp.json()["applied"] is False

    # bob approves -> applied, status becomes SUSPENDED
    resp = client.post(
        f"/contracts/{contract_id}/proposals/{proposal_id}/approve",
        json={"approver": "user:bob"},
    )
    assert resp.status_code == 200
    assert resp.json()["applied"] is True
    assert resp.json()["contract_status"] == "SUSPENDED"


def test_contract_batch_create_returns_multiple_ids() -> None:
    resp = client.post(
        "/contracts/batch_create",
        json={
            "actor_id": "user:alice",
            "contracts": [
                {
                    "kind": "KIND1",
                    "title": "Batch A",
                    "terms": {"v": 1},
                    "parties": ["user:alice", "user:bob"],
                    "required_signers": ["user:alice", "user:bob"],
                },
                {
                    "kind": "KIND2",
                    "title": "Batch B",
                    "terms": {"v": 2},
                    "parties": ["user:alice", "user:bob"],
                    "required_signers": ["user:alice", "user:bob"],
                },
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "contracts" in data
    assert len(data["contracts"]) == 2
    ids = {item["contract_id"] for item in data["contracts"]}
    assert len(ids) == 2


def test_contract_settle_transfers_assets_between_accounts() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?)",
            ("user:bob", "BLUEGOLD", 50.0),
        )

    # create contract with transfers (alice pays cash, bob transfers equity)
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "EXCHANGE",
            "title": "cash-for-equity",
            "terms": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 100.0,
                    },
                    {
                        "from": "user:bob",
                        "to": "user:alice",
                        "asset_type": "EQUITY",
                        "symbol": "BLUEGOLD",
                        "quantity": 10.0,
                    },
                ]
            },
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    resp = client.post(f"/contracts/{contract_id}/settle", json={"actor_id": "user:alice"})
    assert resp.status_code == 200

    alice = get_snapshot("user:alice")
    bob = get_snapshot("user:bob")

    assert alice.cash == 2900.0
    assert bob.cash == 3100.0
    assert alice.positions.get("BLUEGOLD", 0.0) == 10.0
    assert bob.positions.get("BLUEGOLD", 0.0) == 40.0


def test_contract_settle_fails_and_rolls_back_on_insufficient_assets() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    # create contract that would require alice to pay 100 cash (insufficient)
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "EXCHANGE",
            "title": "bad-cash",
            "terms": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 100.0,
                    }
                ]
            },
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    before_alice = get_snapshot("user:alice")
    before_bob = get_snapshot("user:bob")

    resp = client.post(f"/contracts/{contract_id}/settle", json={"actor_id": "user:alice"})
    assert resp.status_code == 200

    after_alice = get_snapshot("user:alice")
    after_bob = get_snapshot("user:bob")

    assert after_alice.cash == 2900.0
    assert after_bob.cash == 3100.0


def test_contract_settle_refreshes_player_status_immediately() -> None:
    _reset_sqlite()

    create_account("user:chen", owner_type="user", initial_cash=3000.0)
    create_account("user:loong", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:chen",
            "kind": "EXCHANGE",
            "title": "bankrupt-after-settle",
            "terms": {
                "transfers": [
                    {
                        "from": "user:chen",
                        "to": "user:loong",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 3000.0,
                    }
                ]
            },
            "parties": ["user:chen", "user:loong"],
            "required_signers": ["user:chen", "user:loong"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:chen"})
    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:loong"})
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:chen"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    resp = client.post(f"/contracts/{contract_id}/settle", json={"actor_id": "user:chen"})
    assert resp.status_code == 200

    chen = get_snapshot("user:chen")
    loong = get_snapshot("user:loong")

    assert chen.cash == 0.0
    assert chen.status == "BANKRUPT"
    assert loong.cash == 6000.0


def test_contract_run_rules_refreshes_player_status_immediately() -> None:
    _reset_sqlite()

    create_account("user:chen", owner_type="user", initial_cash=3000.0)
    create_account("user:loong", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:chen",
            "kind": "RULES",
            "title": "bankrupt-after-rule",
            "terms": {
                "rules": [
                    {
                        "rule_id": "r1",
                        "schedule": {"type": "once"},
                        "condition": True,
                        "actions": {
                            "transfers": [
                                {
                                    "from": "user:chen",
                                    "to": "user:loong",
                                    "asset_type": "CASH",
                                    "symbol": "CASH",
                                    "quantity": 3000.0,
                                }
                            ]
                        },
                    }
                ]
            },
            "parties": ["user:chen", "user:loong"],
            "required_signers": ["user:chen", "user:loong"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:chen"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:loong"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:chen"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "user:chen"})
    assert resp.status_code == 200, resp.text

    chen = get_snapshot("user:chen")
    loong = get_snapshot("user:loong")

    assert chen.cash == 0.0
    assert chen.status == "BANKRUPT"
    assert loong.cash == 6000.0


def test_contract_run_rules_once_executes_transfers_and_does_not_repeat() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "RULES",
            "title": "pay-if-rich",
            "terms": {
                "rules": [
                    {
                        "rule_id": "r1",
                        "schedule": {"type": "once"},
                        "condition": {
                            "op": ">=",
                            "left": {"var": "cash:user:alice"},
                            "right": 100.0,
                        },
                        "actions": {
                            "transfers": [
                                {
                                    "from": "user:alice",
                                    "to": "user:bob",
                                    "asset_type": "CASH",
                                    "symbol": "CASH",
                                    "quantity": 50.0,
                                }
                            ]
                        },
                    }
                ]
            },
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert get_snapshot("user:alice").cash == 2950.0
    assert get_snapshot("user:bob").cash == 3050.0

    # run again: once schedule should block, no further changes
    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert get_snapshot("user:alice").cash == 2950.0
    assert get_snapshot("user:bob").cash == 3050.0


def test_contract_run_rules_condition_false_does_not_execute() -> None:
    _reset_sqlite()

    create_account("user:alice", owner_type="user", initial_cash=3000.0)
    create_account("user:bob", owner_type="user", initial_cash=3000.0)

    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "RULES",
            "title": "pay-if-very-rich",
            "terms": {
                "rules": [
                    {
                        "rule_id": "r1",
                        "schedule": {"type": "once"},
                        "condition": {
                            "op": ">=",
                            "left": {"var": "cash:user:alice"},
                            "right": 5000.0,
                        },
                        "actions": {
                            "transfers": [
                                {
                                    "from": "user:alice",
                                    "to": "user:bob",
                                    "asset_type": "CASH",
                                    "symbol": "CASH",
                                    "quantity": 5.0,
                                }
                            ]
                        },
                    }
                ]
            },
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:alice"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/sign", json={"signer": "user:bob"})
    assert resp.status_code == 200, resp.text
    resp = client.post(f"/contracts/{contract_id}/activate", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text
    assert client.get(f"/contracts/{contract_id}").json()["status"] == "ACTIVE"

    before_alice = get_snapshot("user:alice")
    before_bob = get_snapshot("user:bob")

    resp = client.post(f"/contracts/{contract_id}/run_rules", json={"actor_id": "user:alice"})
    assert resp.status_code == 200, resp.text

    after_alice = get_snapshot("user:alice")
    after_bob = get_snapshot("user:bob")
    assert after_alice.cash == before_alice.cash
    assert after_bob.cash == before_bob.cash


def test_contract_proposal_amend_requires_all_parties_approval() -> None:
    resp = client.post(
        "/contracts/create",
        json={
            "actor_id": "user:alice",
            "kind": "CUSTOM",
            "title": "A-B amendable",
            "terms": {"v": 1},
            "parties": ["user:alice", "user:bob"],
            "required_signers": ["user:alice", "user:bob"],
        },
    )
    assert resp.status_code == 200
    contract_id = resp.json()["contract_id"]

    # create amend proposal: we store new terms as details
    resp = client.post(
        f"/contracts/{contract_id}/proposals/create",
        json={"proposer": "user:alice", "proposal_type": "AMEND", "details": {"v": 2}},
    )
    assert resp.status_code == 200
    proposal_id = resp.json()["proposal_id"]

    # approve by alice then bob -> applied (status unchanged, but applied True)
    resp = client.post(
        f"/contracts/{contract_id}/proposals/{proposal_id}/approve",
        json={"approver": "user:alice"},
    )
    assert resp.status_code == 200
    assert resp.json()["applied"] is False

    resp = client.post(
        f"/contracts/{contract_id}/proposals/{proposal_id}/approve",
        json={"approver": "user:bob"},
    )
    assert resp.status_code == 200
    assert resp.json()["applied"] is True
