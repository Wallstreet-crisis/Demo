from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.contracts import init_contracts_schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.infra.sqlite.rights import init_rights_schema
from ifrontier.services.rights import (
    RightUnavailableError,
    RightVersionError,
    cancel_credential,
    consume_credential,
    get_credential,
    issue_credential,
    lock_credential,
    transfer_credential,
    unlock_credential,
    verify_credential,
)
from ifrontier.services.contracts import ContractService


NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
FUTURE = NOW + timedelta(days=1)
SLOT = f"slot-{uuid4().hex[:8]}"
LOGISTICS = "project:logistics"
BLUEGOLD = "project:bluegold"
BANK = "project:bank"
LOGISTICS_CONTROLLER = "user:logistics"
BLUEGOLD_CONTROLLER = "user:bluegold"


@pytest.fixture
def isolated_rights(tmp_path, monkeypatch):
    room = f"rights-{uuid4().hex}"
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
    init_rights_schema()
    for account_id in (LOGISTICS, BLUEGOLD, BANK):
        create_account(account_id, owner_type="user", initial_cash=100_000.0)
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _issue(**overrides):
    params = {
        "credential_id": SLOT,
        "kind": "SHIPPING_SLOT",
        "issuer_id": "project:carrier",
        "holder_id": LOGISTICS,
        "subject_id": "voyage-bluegold-1",
        "event_id": f"issue-{uuid4().hex}",
        "expires_at": FUTURE,
        "now": NOW,
    }
    params.update(overrides)
    return issue_credential(**params)


def test_issue_and_visibility_boundary(isolated_rights: str) -> None:
    _issue()
    holder_view = get_credential(SLOT, viewer_id=LOGISTICS, at=NOW)
    assert holder_view is not None and holder_view["valid"] is True
    assert holder_view["holder_id"] == LOGISTICS
    assert holder_view["issuer_id"] == "project:carrier"

    outsider = get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)
    assert outsider is not None and outsider["valid"] is True
    assert outsider["holder_visible"] is False
    assert "holder_id" not in outsider and "issuer_id" not in outsider

    assert verify_credential(SLOT, holder_id=LOGISTICS, subject_id="voyage-bluegold-1", at=NOW)["valid"]
    mismatch = verify_credential(SLOT, holder_id=BLUEGOLD, at=NOW)
    assert mismatch["valid"] is False and mismatch["reason"] == "HOLDER_MISMATCH"
    assert verify_credential(SLOT, holder_id=LOGISTICS, subject_id="wrong", at=NOW)["reason"] == "SUBJECT_MISMATCH"
    assert verify_credential("unknown", holder_id=LOGISTICS, at=NOW)["reason"] == "UNKNOWN_CREDENTIAL"


def test_transfer_is_versioned_idempotent_and_rejects_stale_version(
    isolated_rights: str,
) -> None:
    _issue()
    event_id = f"xfer-{uuid4().hex}"
    first = transfer_credential(
        credential_id=SLOT,
        from_holder=LOGISTICS,
        to_holder=BLUEGOLD,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert first["version"] == 2
    assert get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)["holder_id"] == BLUEGOLD

    retry = transfer_credential(
        credential_id=SLOT,
        from_holder=LOGISTICS,
        to_holder=BLUEGOLD,
        expected_version=1,
        event_id=event_id,
        now=NOW,
    )
    assert retry["idempotent"] is True
    assert retry["version"] == 2
    assert get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)["version"] == 2

    with pytest.raises(RightVersionError):
        transfer_credential(
            credential_id=SLOT,
            from_holder=BLUEGOLD,
            to_holder=BANK,
            expected_version=1,
            event_id=f"stale-{uuid4().hex}",
            now=NOW,
        )
    with pytest.raises(Exception):
        transfer_credential(
            credential_id=SLOT,
            from_holder=LOGISTICS,
            to_holder=BANK,
            expected_version=2,
            event_id=f"wrong-holder-{uuid4().hex}",
            now=NOW,
        )


def test_concurrent_transfer_of_same_version_has_at_most_one_winner(
    isolated_rights: str,
) -> None:
    _issue()
    room = isolated_rights
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]
    targets = [BLUEGOLD, BANK]

    def worker(index: int) -> None:
        room_id_var.set(room)
        try:
            barrier.wait(timeout=10)
            transfer_credential(
                credential_id=SLOT,
                from_holder=LOGISTICS,
                to_holder=targets[index],
                expected_version=1,
                event_id=f"race-{index}-{uuid4().hex}",
                now=NOW,
            )
            results[index] = "ok"
        except Exception as exc:
            results[index] = exc
        finally:
            close_connection(room)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert all(not thread.is_alive() for thread in threads)
    assert sum(1 for result in results if result == "ok") == 1
    issuer_view = get_credential(SLOT, viewer_id="project:carrier", at=NOW)
    assert issuer_view is not None
    assert issuer_view["holder_id"] in {BLUEGOLD, BANK}
    assert issuer_view["version"] == 2
    # The winning target sees itself as holder; the losing target only gets
    # the opacity-preserving public view.
    winner = issuer_view["holder_id"]
    loser = BANK if winner == BLUEGOLD else BLUEGOLD
    assert get_credential(SLOT, viewer_id=winner, at=NOW)["holder_id"] == winner
    assert get_credential(SLOT, viewer_id=loser, at=NOW).get("holder_visible") is False


def test_lock_expiry_releases_and_consume_is_single_use(isolated_rights: str) -> None:
    _issue()
    locked = lock_credential(
        credential_id=SLOT,
        holder_id=LOGISTICS,
        locked_by=BLUEGOLD,
        expected_version=1,
        event_id=f"lock-{uuid4().hex}",
        lock_expires_at=NOW + timedelta(seconds=10),
        now=NOW,
    )
    assert locked["version"] == 2
    assert verify_credential(SLOT, holder_id=LOGISTICS, at=NOW + timedelta(seconds=5))["reason"] == "LOCKED"
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=SLOT,
            holder_id=LOGISTICS,
            expected_version=2,
            event_id=f"early-{uuid4().hex}",
            now=NOW + timedelta(seconds=5),
        )

    # Past the lock expiry the next operation releases it automatically.
    assert verify_credential(SLOT, holder_id=LOGISTICS, at=NOW + timedelta(seconds=11))["valid"]
    released = get_credential(SLOT, viewer_id=LOGISTICS, at=NOW + timedelta(seconds=11))
    assert released["status"] == "ACTIVE"
    version = released["version"]
    consumed = consume_credential(
        credential_id=SLOT,
        holder_id=LOGISTICS,
        expected_version=version,
        event_id=f"use-{uuid4().hex}",
        now=NOW + timedelta(seconds=12),
    )
    assert consumed["event_type"] == "USED"
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=SLOT,
            holder_id=LOGISTICS,
            expected_version=version + 1,
            event_id=f"use-again-{uuid4().hex}",
            now=NOW + timedelta(seconds=13),
        )


def test_unlock_and_cancel_paths(isolated_rights: str) -> None:
    _issue()
    locked = lock_credential(
        credential_id=SLOT,
        holder_id=LOGISTICS,
        locked_by=BLUEGOLD,
        expected_version=1,
        event_id=f"lock-{uuid4().hex}",
        now=NOW,
    )
    unlocked = unlock_credential(
        credential_id=SLOT,
        holder_id=LOGISTICS,
        expected_version=locked["version"],
        event_id=f"unlock-{uuid4().hex}",
        now=NOW,
    )
    assert unlocked["version"] == locked["version"] + 1
    assert get_credential(SLOT, viewer_id=LOGISTICS, at=NOW)["status"] == "ACTIVE"

    cancelled = cancel_credential(
        credential_id=SLOT,
        actor_id="project:carrier",
        expected_version=unlocked["version"],
        event_id=f"cancel-{uuid4().hex}",
        now=NOW,
    )
    assert cancelled["event_type"] == "CANCELLED"
    with pytest.raises(RightUnavailableError):
        transfer_credential(
            credential_id=SLOT,
            from_holder=LOGISTICS,
            to_holder=BLUEGOLD,
            expected_version=cancelled["version"],
            event_id=f"after-cancel-{uuid4().hex}",
            now=NOW,
        )


def test_expired_credential_cannot_be_transferred(isolated_rights: str) -> None:
    _issue(expires_at=NOW + timedelta(seconds=5))
    with pytest.raises(RightUnavailableError):
        transfer_credential(
            credential_id=SLOT,
            from_holder=LOGISTICS,
            to_holder=BLUEGOLD,
            expected_version=1,
            event_id=f"late-{uuid4().hex}",
            now=NOW + timedelta(seconds=6),
        )
    row = get_credential(SLOT, viewer_id=LOGISTICS, at=NOW + timedelta(seconds=6))
    assert row["status"] == "EXPIRED"


def test_contract_can_exchange_cash_and_shipping_right_atomically(
    isolated_rights: str, monkeypatch
) -> None:
    _issue()
    from ifrontier.infra.sqlite.ledger import get_snapshot
    from ifrontier.infra.sqlite.rights import list_right_events

    now_text = NOW.isoformat()
    monkeypatch.setenv("IF_GAME_NOW_UTC", now_text)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    service = ContractService(SqliteEventStore())
    terms = {
        "rules": [
            {
                "rule_id": "swap",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
                    "transfers": [
                        {
                            "from": BLUEGOLD,
                            "to": LOGISTICS,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 80.0,
                        },
                        {
                            "from": LOGISTICS,
                            "to": BLUEGOLD,
                            "asset_type": "RIGHT",
                            "symbol": SLOT,
                            "quantity": 1.0,
                        },
                    ]
                },
            }
        ]
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="buy backup slot",
        terms=terms,
        parties=[BLUEGOLD, LOGISTICS, BLUEGOLD_CONTROLLER, LOGISTICS_CONTROLLER],
        required_signers=[BLUEGOLD, LOGISTICS, BLUEGOLD_CONTROLLER, LOGISTICS_CONTROLLER],
        actor_id=BLUEGOLD,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    service.sign_contract(contract_id=contract_id, signer=BLUEGOLD)
    service.sign_contract(contract_id=contract_id, signer=LOGISTICS)
    service.sign_contract(contract_id=contract_id, signer=BLUEGOLD_CONTROLLER)
    service.sign_contract(contract_id=contract_id, signer=LOGISTICS_CONTROLLER)
    service.activate_contract(contract_id=contract_id, actor_id=BLUEGOLD)
    service.run_rules(contract_id=contract_id, actor_id=BLUEGOLD)

    assert get_snapshot(BLUEGOLD).cash == pytest.approx(99_920.0)
    assert get_snapshot(LOGISTICS).cash == pytest.approx(100_080.0)
    buyer_view = get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)
    assert buyer_view["holder_id"] == BLUEGOLD
    assert buyer_view["version"] == 2
    assert any(event["event_type"] == "TRANSFERRED" for event in list_right_events(SLOT))

    # Retrying the settled contract cannot pay or transfer the right twice.
    service.run_rules(contract_id=contract_id, actor_id=BLUEGOLD)
    assert get_snapshot(BLUEGOLD).cash == pytest.approx(99_920.0)
    assert get_snapshot(LOGISTICS).cash == pytest.approx(100_080.0)
    assert get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)["version"] == 2

    # A second contract from the old holder cannot deliver a right it no
    # longer owns, and its cash leg must not move either.
    stale_contract = service.create_contract(
        kind="RULES",
        title="stale slot sale",
        terms=terms,
        parties=[BLUEGOLD, LOGISTICS, BLUEGOLD_CONTROLLER, LOGISTICS_CONTROLLER],
        required_signers=[BLUEGOLD, LOGISTICS, BLUEGOLD_CONTROLLER, LOGISTICS_CONTROLLER],
        actor_id=BLUEGOLD,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    service.sign_contract(contract_id=stale_contract, signer=BLUEGOLD)
    service.sign_contract(contract_id=stale_contract, signer=LOGISTICS)
    service.sign_contract(contract_id=stale_contract, signer=BLUEGOLD_CONTROLLER)
    service.sign_contract(contract_id=stale_contract, signer=LOGISTICS_CONTROLLER)
    service.activate_contract(contract_id=stale_contract, actor_id=BLUEGOLD)
    service.run_rules(contract_id=stale_contract, actor_id=BLUEGOLD)
    assert get_snapshot(BLUEGOLD).cash == pytest.approx(99_920.0)
    assert get_snapshot(LOGISTICS).cash == pytest.approx(100_080.0)
    assert get_credential(SLOT, viewer_id=BLUEGOLD, at=NOW)["holder_id"] == BLUEGOLD
