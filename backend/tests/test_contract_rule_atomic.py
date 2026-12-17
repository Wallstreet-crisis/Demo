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

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite.contracts import (
    get_contract,
    init_contracts_schema,
    save_contract_rule_state,
)
from ifrontier.infra.sqlite.db import (
    close_connection,
    get_connection,
    room_id_var,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import contracts as contracts_module
from ifrontier.services.contracts import ContractService, trusted_system_execution


@pytest.fixture
def isolated_rule_db(tmp_path, monkeypatch):
    room = f"test_contract_rule_atomic_{uuid4().hex}"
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


def _event_type_text(event: object) -> str:
    event_type = getattr(event, "event_type", "")
    return str(getattr(event_type, "value", event_type))


class _FailOnRuleExecutedEventStore(SqliteEventStore):
    def append(self, event: EventEnvelopeJson) -> None:
        if "rule_executed" in _event_type_text(event).lower():
            raise RuntimeError("injected rule event failure")
        super().append(event)


class _FailOnDefaultedEventStore(SqliteEventStore):
    def append(self, event: EventEnvelopeJson) -> None:
        if "defaulted" in _event_type_text(event).lower():
            raise RuntimeError("injected defaulted event failure")
        super().append(event)


def _new_service(store: SqliteEventStore | None = None) -> ContractService:
    return ContractService(store if store is not None else SqliteEventStore())


def _seed_accounts() -> None:
    create_account("user:alice", owner_type="user", initial_cash=50000.0)
    create_account("user:bob", owner_type="user", initial_cash=10000.0)


def _make_active_rule_contract(
    service: ContractService,
    *,
    rules: list[dict] | None = None,
    amount: float = 4000.0,
    title: str = "atomic rules",
    parties: list[str] | None = None,
    required_signers: list[str] | None = None,
) -> str:
    if rules is None:
        rules = [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {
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
            }
        ]
    parties = list(parties or ["user:alice", "user:bob"])
    required_signers = list(required_signers or ["user:alice", "user:bob"])
    contract_id = service.create_contract(
        kind="RULES",
        title=title,
        terms={"rules": rules},
        parties=parties,
        required_signers=required_signers,
        actor_id="user:alice",
    )
    for signer in required_signers:
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")
    assert get_contract(contract_id).status == "ACTIVE"
    return contract_id


def _contract_events(contract_id: str, event_type_part: str | None = None) -> list[tuple[str, str]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT event_type, payload_json FROM events WHERE contract_id = ? ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    if event_type_part is not None:
        rows = [r for r in rows if event_type_part.lower() in str(r["event_type"]).lower()]
    return [(str(r["event_type"]), str(r["payload_json"])) for r in rows]


def _ledger_rows() -> list[tuple[str, float]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT account_id, delta FROM ledger_entries ORDER BY account_id, delta"
    ).fetchall()
    return [(str(r["account_id"]), float(r["delta"])) for r in rows]


def _balances() -> tuple[float, float]:
    return get_snapshot("user:alice").cash, get_snapshot("user:bob").cash


def test_once_rule_executes_once_and_retry_does_not_pay_twice(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service)

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert _ledger_rows() == [("user:alice", -4000.0), ("user:bob", 4000.0)]
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert get_contract(contract_id).status == "SETTLED"
    executed_events = _contract_events(contract_id, "rule_executed")
    assert len(executed_events) == 1
    events_after_first = _contract_events(contract_id)

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert _ledger_rows() == [("user:alice", -4000.0), ("user:bob", 4000.0)]
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert _contract_events(contract_id) == events_after_first


def test_rule_event_failure_rolls_back_money_state_and_events(isolated_rule_db: str) -> None:
    _seed_accounts()
    setup_service = _new_service()
    contract_id = _make_active_rule_contract(setup_service)
    events_before = _contract_events(contract_id)

    failing_service = _new_service(_FailOnRuleExecutedEventStore())
    with pytest.raises(RuntimeError, match="injected rule event failure"):
        failing_service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before

    setup_service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert len(_contract_events(contract_id, "rule_executed")) == 1


def test_rule_state_write_failure_rolls_back_transfer_and_events(
    isolated_rule_db: str, monkeypatch
) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service)
    events_before = _contract_events(contract_id)

    def _fail_save(contract_id_arg: str, rule_state: dict) -> None:
        raise RuntimeError("injected rule_state failure")

    monkeypatch.setattr(contracts_module, "sqlite_save_contract_rule_state", _fail_save)
    with pytest.raises(RuntimeError, match="injected rule_state failure"):
        service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before

    monkeypatch.undo()
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1


def test_defaulted_status_write_failure_leaves_no_partial_default(
    isolated_rule_db: str, monkeypatch
) -> None:
    create_account("user:alice", owner_type="user", initial_cash=1000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _new_service()
    # 4000 超出 alice 余额，按既有部分履约规则产生违约；保存违约终态失败时
    # 已发生的部分划拨、事件和计数都必须一起回滚。
    contract_id = _make_active_rule_contract(service, amount=4000.0)
    events_before = _contract_events(contract_id)

    from ifrontier.infra.sqlite import contracts as sqlite_contracts

    original_update = sqlite_contracts.update_contract_status

    def _fail_defaulted(contract_id_arg: str, new_status: str, **kwargs) -> None:
        if new_status == "DEFAULTED":
            raise RuntimeError("injected defaulted status failure")
        return original_update(contract_id_arg, new_status, **kwargs)

    monkeypatch.setattr(contracts_module, "sqlite_update_contract_status", _fail_defaulted)
    with pytest.raises(RuntimeError, match="injected defaulted status failure"):
        service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(1000.0), pytest.approx(0.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before

    monkeypatch.undo()
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    # 既有合法部分履约仍生效：最多支付全部可用现金，并把合约标为违约。
    assert _balances() == (pytest.approx(0.0), pytest.approx(1000.0))
    assert get_contract(contract_id).status == "DEFAULTED"
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert len(_contract_events(contract_id, "defaulted")) == 1


def test_defaulted_event_failure_rolls_back_partial_transfer(isolated_rule_db: str) -> None:
    create_account("user:alice", owner_type="user", initial_cash=1000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    setup_service = _new_service()
    contract_id = _make_active_rule_contract(setup_service, amount=4000.0)
    events_before = _contract_events(contract_id)

    failing_service = _new_service(_FailOnDefaultedEventStore())
    with pytest.raises(RuntimeError, match="injected defaulted event failure"):
        failing_service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(1000.0), pytest.approx(0.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before


def test_concurrent_manual_and_scheduled_trigger_pay_once(isolated_rule_db: str) -> None:
    _seed_accounts()
    contract_id = _make_active_rule_contract(_new_service())
    room = isolated_rule_db
    barrier = threading.Barrier(2)
    results: list[object] = [None, None]
    actors = ["user:alice", "system:tick"]

    def worker(index: int) -> None:
        room_id_var.set(room)
        try:
            local_service = _new_service()
            barrier.wait(timeout=10)
            if actors[index] == "system:tick":
                with trusted_system_execution():
                    local_service.run_rules(contract_id=contract_id, actor_id=actors[index])
            else:
                local_service.run_rules(contract_id=contract_id, actor_id=actors[index])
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
    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert _ledger_rows() == [("user:alice", -4000.0), ("user:bob", 4000.0)]
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert len(_contract_events(contract_id, "rule_executed")) == 1


def test_run_rules_inside_outer_transaction_rolls_back_with_outer(
    isolated_rule_db: str,
) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service)
    events_before = _contract_events(contract_id)

    with pytest.raises(RuntimeError, match="outer rollback"):
        with transaction():
            service.run_rules(contract_id=contract_id, actor_id="user:alice")
            assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
            raise RuntimeError("outer rollback")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before


def test_forged_system_tick_string_cannot_claim_system_identity(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = service.create_contract(
        kind="RULES",
        title="scheduled only",
        terms={
            "rules": [
                {
                    "rule_id": "r1",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {
                        "transfers": [
                            {
                                "from": "user:alice",
                                "to": "user:bob",
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": 4000.0,
                            }
                        ]
                    },
                }
            ]
        },
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        trigger_policy={
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}
        },
        actor_id="user:alice",
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")

    with pytest.raises(ValueError, match="scheduled-only"):
        service.run_rules(contract_id=contract_id, actor_id="system:tick")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert get_contract(contract_id).status == "ACTIVE"
    assert _ledger_rows() == []

    with trusted_system_execution():
        service.run_rules(contract_id=contract_id, actor_id="system:tick")
    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1


def test_run_rules_inner_failure_rolls_back_to_savepoint_only(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service)
    events_before = _contract_events(contract_id)
    failing_service = _new_service(_FailOnRuleExecutedEventStore())

    with transaction():
        conn = get_connection()
        conn.execute(
            "UPDATE contracts SET title = ? WHERE contract_id = ?",
            ("outer-marker", contract_id),
        )
        with pytest.raises(RuntimeError, match="injected rule event failure"):
            failing_service.run_rules(contract_id=contract_id, actor_id="user:alice")
        assert get_contract(contract_id).title == "outer-marker"
        assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
        assert get_contract(contract_id).status == "ACTIVE"
        assert _contract_events(contract_id) == events_before

    assert get_contract(contract_id).title == "outer-marker"
    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert get_contract(contract_id).status == "ACTIVE"


def test_second_rule_failure_rolls_back_first_rule_as_one_transaction(
    isolated_rule_db: str,
) -> None:
    _seed_accounts()
    service = _new_service()
    rules = [
        {
            "rule_id": "first",
            "schedule": {"type": "once"},
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 1000.0,
                    }
                ]
            },
        },
        {
            "rule_id": "second",
            "schedule": {"type": "once"},
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:ghost",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 1.0,
                    }
                ]
            },
        },
    ]
    contract_id = _make_active_rule_contract(
        service,
        rules=rules,
        parties=["user:alice", "user:bob", "user:ghost"],
        # user:ghost is the unsigned payer in the old fixture; sign it as the
        # controller of its own leg so activation passes and the second rule
        # still fails economically (missing account) as this test intends.
        required_signers=["user:alice", "user:bob", "user:ghost"],
        title="second rule rollback",
    )
    events_before = _contract_events(contract_id)

    with pytest.raises(ValueError):
        service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert _ledger_rows() == []
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    assert _contract_events(contract_id) == events_before


def test_condition_false_does_not_pay_and_is_not_counted_as_run(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    rules = [
        {
            "rule_id": "r1",
            "schedule": {"type": "once"},
            "condition": {
                "op": ">",
                "left": {"var": "cash:user:bob"},
                "right": 999999,
            },
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 4000.0,
                    }
                ]
            },
        }
    ]
    contract_id = _make_active_rule_contract(service, rules=rules)

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert get_contract(contract_id).rule_state == {}
    assert get_contract(contract_id).status == "ACTIVE"
    events = _contract_events(contract_id, "rule_executed")
    assert len(events) == 1
    assert '"executed":false' in events[0][1].replace(" ", "")
    assert '"evaluated":true' in events[0][1].replace(" ", "")


def test_later_rule_in_same_run_sees_earlier_rule_run_count(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    rules = [
        {
            "rule_id": "first",
            "schedule": {"type": "once"},
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 1000.0,
                    }
                ]
            },
        },
        {
            "rule_id": "second",
            "schedule": {"type": "once"},
            "condition": {
                "op": ">=",
                "left": {"var": "contract.runs:first"},
                "right": 1,
            },
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 1000.0,
                    }
                ]
            },
        },
    ]
    contract_id = _make_active_rule_contract(service, rules=rules)

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(48000.0), pytest.approx(12000.0))
    state = get_contract(contract_id).rule_state
    assert state["first"]["runs"] == 1
    assert state["second"]["runs"] == 1
    assert get_contract(contract_id).status == "SETTLED"


def _interval_rule(interval_seconds: int = 3600, max_runs: int = 2) -> list[dict]:
    return [
        {
            "rule_id": "r1",
            "schedule": {
                "type": "interval",
                "interval_seconds": interval_seconds,
                "max_runs": max_runs,
            },
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 4000.0,
                    }
                ]
            },
        }
    ]


def test_interval_not_due_does_not_pay_or_count_run(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service, rules=_interval_rule())
    save_contract_rule_state(
        contract_id,
        {"r1": {"runs": 1, "last_run_at": datetime.now(timezone.utc).isoformat()}},
    )

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(50000.0), pytest.approx(10000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert get_contract(contract_id).status == "ACTIVE"
    events = _contract_events(contract_id, "rule_executed")
    assert len(events) == 1
    payload = events[0][1].replace(" ", "")
    assert '"evaluated":false' in payload
    assert '"executed":false' in payload
    assert "scheduleblocked" in payload.lower()


def test_interval_due_executes_once_and_respects_max_runs(isolated_rule_db: str) -> None:
    _seed_accounts()
    service = _new_service()
    contract_id = _make_active_rule_contract(service, rules=_interval_rule())
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    save_contract_rule_state(contract_id, {"r1": {"runs": 0, "last_run_at": old}})

    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert get_contract(contract_id).status == "ACTIVE"

    # 达到 max_runs 后不再付款；已执行次数保持不变。
    save_contract_rule_state(
        contract_id,
        {
            "r1": {
                "runs": 2,
                "last_run_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            }
        },
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    assert _balances() == (pytest.approx(46000.0), pytest.approx(14000.0))
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2
    assert get_contract(contract_id).status == "SETTLED"
    events = _contract_events(contract_id, "rule_executed")
    assert len(events) == 2
    assert '"executed":false' in events[-1][1].replace(" ", "")
