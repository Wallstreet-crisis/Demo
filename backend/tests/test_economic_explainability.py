"""Acceptance tests for deterministic read-only economic explanations (设计 14).

Every test uses a real isolated SQLite room (``tmp_path`` + ``room_id_var``),
the real ``ContractService``, real ledger/rights helpers and the real
bluegold scenario service.  No model or network is called.  Reads are checked
against database fingerprints and repeated/reconnected/concurrent reads.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.db import (
    close_connection,
    get_connection,
    room_id_var,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot, spend_cash
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.economic_explain import (
    compare_account_paths,
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_role_review,
    explain_settlement_event,
)


# ---------------------------------------------------------------------------
# Stable test timestamps
# ---------------------------------------------------------------------------

T0 = "2026-03-01T00:00:00+00:00"
T1 = "2026-03-01T01:00:00+00:00"
T2 = "2026-03-01T02:00:00+00:00"
T3 = "2026-03-01T03:00:00+00:00"
T4 = "2026-03-01T04:00:00+00:00"
T5 = "2026-03-01T05:00:00+00:00"

D1 = "2026-12-16T09:00:00+00:00"
D2_12 = "2026-12-17T12:00:00+00:00"
D2_15 = "2026-12-17T15:00:00+00:00"
DEADLINE = "2026-12-17T16:00:00+00:00"
D3_12 = "2026-12-18T12:00:00+00:00"

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_STRIP_KEYS = {
    "event_id",
    "entry_id",
    "entry_ids",
    "ledger_entry_ids",
    "execution_event_id",
    "settlement_event_id",
    "contract_id",
    "commit_order",
    "ledger_order",
    "recorded_at",
    "from_entry_id",
    "to_entry_id",
    "from_ledger_order",
    "to_ledger_order",
    "right_event_id",
    "ref",
    "source_event_id",
    "approval_event_id",
    "correlation_id",
    "causation_id",
    "matched_formula_leg_index",
    "index_in_period_entries",
}
_STATE_TABLES = (
    "accounts",
    "positions",
    "ledger_entries",
    "contracts",
    "proposals",
    "events",
    "rights",
    "right_events",
    "game_meta",
    "orders",
    "market_trades",
)


# ---------------------------------------------------------------------------
# Room / clock fixtures
# ---------------------------------------------------------------------------


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms = []

    def new_room(self) -> str:
        rid = f"explain-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        init_schema()
        self.rooms.append(rid)
        return rid

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    @contextmanager
    def use(self, room: str):
        token = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token)


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "rooms"

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    for key in (
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO",
        "IF_CLOSING_BUFFER_RATIO",
        "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)
    state = _Env(monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


# ---------------------------------------------------------------------------
# Contract / fixture helpers
# ---------------------------------------------------------------------------


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _transfer(from_account: str, to_account: str, quantity, *, asset_type="CASH", symbol="CASH"):
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": asset_type,
        "symbol": symbol,
        "quantity": quantity,
    }


def _rule(rule_id: str, transfers, *, condition=True, schedule=None, expr=False):
    if expr:
        from ifrontier.services.contract_rules import parse_transfers  # noqa: F401

    rule = {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": transfers},
    }
    return rule


def _create_contract(
    service: ContractService,
    *,
    title: str,
    rules,
    parties,
    required_signers,
    creator: str,
    default_policy=None,
    trigger_policy=None,
    kind: str = "RULES",
    signers=None,
    activate: bool = True,
    activate_actor=None,
    memo=None,
) -> str:
    terms = {"rules": rules}
    if default_policy is not None:
        terms["default_policy"] = default_policy
    if memo is not None:
        terms["memo"] = memo
    contract_id = service.create_contract(
        kind=kind,
        title=title,
        terms=terms,
        parties=list(parties),
        required_signers=list(required_signers),
        actor_id=creator,
        trigger_policy=trigger_policy,
    )
    for signer in signers if signers is not None else required_signers:
        service.sign_contract(contract_id=contract_id, signer=signer)
    if activate:
        service.activate_contract(contract_id=contract_id, actor_id=activate_actor or creator)
    return contract_id


def _simple_contract(
    service: ContractService,
    *,
    rule_id: str = "r1",
    transfers,
    parties=(),
    required_signers=(),
    creator: str = "user:alice",
    title: str = "test contract",
    default_policy=None,
    trigger_policy=None,
    condition=True,
    schedule=None,
    memo=None,
    activate: bool = True,
) -> str:
    return _create_contract(
        service,
        title=title,
        rules=[_rule(rule_id, transfers, condition=condition, schedule=schedule)],
        parties=list(parties) or [creator],
        required_signers=list(required_signers) or [creator],
        creator=creator,
        default_policy=default_policy,
        trigger_policy=trigger_policy,
        memo=memo,
        activate=activate,
    )


def _fingerprint(room: str | None = None) -> dict:
    conn = get_connection()
    counts = {}
    for table in _STATE_TABLES:
        try:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = int(row[0] or 0)
        except Exception:
            counts[table] = None
    accounts = {}
    for row in conn.execute("SELECT account_id, cash, status, total_valuation FROM accounts ORDER BY account_id"):
        accounts[str(row["account_id"])] = {
            "cash": float(row["cash"]),
            "status": str(row["status"]),
            "total_valuation": float(row["total_valuation"]),
        }
    contracts = {}
    for row in conn.execute(
        "SELECT contract_id, status, rule_state_json, updated_at, title FROM contracts ORDER BY contract_id"
    ):
        contracts[str(row["contract_id"])] = {
            "status": str(row["status"]),
            "rule_state": str(row["rule_state_json"]),
            "updated_at": str(row["updated_at"]),
            "title": str(row["title"]),
        }
    rights = {}
    for row in conn.execute(
        "SELECT credential_id, holder_id, status, version, expires_at FROM rights ORDER BY credential_id"
    ):
        rights[str(row["credential_id"])] = {
            "holder": str(row["holder_id"]),
            "status": str(row["status"]),
            "version": int(row["version"]),
            "expires_at": row["expires_at"],
        }
    return {
        "total_changes": int(conn.total_changes),
        "counts": counts,
        "accounts": accounts,
        "contracts": contracts,
        "rights": rights,
    }


def _strip_ids(value):
    if isinstance(value, dict):
        return {
            key: _strip_ids(item)
            for key, item in value.items()
            if key not in _STRIP_KEYS
        }
    if isinstance(value, list):
        return [_strip_ids(item) for item in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    return value


def _business_view(explanation: dict) -> dict:
    keys = (
        "summary",
        "execution",
        "condition",
        "formula",
        "actual",
        "settlement",
        "obligations",
        "rights",
        "changes",
        "claims",
        "coverage",
        "unknowns",
        "terms",
        "graphs",
    )
    stripped = _strip_ids(explanation)
    return {key: stripped.get(key) for key in keys if key in stripped}


def _event_count(contract_id: str) -> int:
    row = get_connection().execute(
        "SELECT COUNT(*) FROM events WHERE contract_id = ?", (contract_id,)
    ).fetchone()
    return int(row[0] or 0)


def _rule_event_rows(contract_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, payload_json FROM events WHERE contract_id = ? ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    out = []
    for row in rows:
        if "rule_executed" in str(row["event_type"]).lower():
            out.append({"event_id": row["event_id"], "payload": json.loads(row["payload_json"] or "{}")})
    return out


def _ledger_rows(account_id: str | None = None) -> list[dict]:
    conn = get_connection()
    if account_id is None:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries ORDER BY rowid"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries WHERE account_id = ? ORDER BY rowid",
            (account_id,),
        ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 01: executed once, paid zero; scheduled skips do not emit events
# ---------------------------------------------------------------------------


def test_01_executed_once_paid_zero_and_scheduled_skips_do_not_emit_events(env):
    room = env.new_room()
    env.set_time(T0)
    # Keep the acting account above the bankruptcy threshold (2720) so the
    # same actor can create further test contracts; the obligation is larger
    # than the balance to produce the all-or-nothing zero-fill default.
    create_account("user:alice", owner_type="user", initial_cash=10000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _service()
    # All-or-nothing: only 100 available against a 150 obligation -> fill_ratio=0,
    # runs=1, executed=true, zero ledger legs, DEFAULTED.
    contract_id = _simple_contract(
        service,
        rule_id="r1",
        transfers=[_transfer("user:alice", "user:bob", 15000.0)],
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")

    from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row

    row = get_contract_row(contract_id)
    assert row is not None and row.status == "DEFAULTED"
    assert row.rule_state["r1"]["runs"] == 1
    assert _ledger_rows() == []
    events = _rule_event_rows(contract_id)
    assert len(events) == 1
    assert events[0]["payload"]["executed"] is True
    assert events[0]["payload"]["evaluated"] is True

    result = explain_contract_execution(contract_id, observer="user:alice", rule_id="r1")
    assert result["status"] == "ok"
    assert result["execution"]["executed"] is True
    assert result["execution"]["run_index"] == 1
    assert result["execution"]["runs_after"] == 1
    assert result["execution"]["execution_state"] == "executed_defaulted_zero_paid"
    assert result["actual"]["state"] == "executed_zero_paid"
    assert result["actual"]["proven_zero"] is True
    assert result["actual"]["cash_total"] == 0.0
    assert result["actual"]["legs"] == []
    assert result["claims"]["can_claim_money_arrived"] is False
    assert result["formula"]["status"] == "known"
    assert result["formula"]["cash_total"] == pytest.approx(15000.0)
    assert result["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(15000.0)
    assert result["settlement"]["contract_status_current"] == "DEFAULTED"
    assert result["settlement"]["settled"] is False
    assert result["settlement"]["defaulted"] is True
    assert result["obligations"]["independent_debt"]["status"] == "unknown"
    assert result["obligations"]["still_owed"]["amount"] is None
    # No arrival claim may be made from executed/runs/DEFAULTED alone.
    assert "到账" not in result["summary"]
    assert "实付" in result["summary"]
    assert "不得据此认定任何款项已支付" in result["summary"]
    # New events record the actual availability that caused the default.
    default_evidence = result["default_evidence"]
    assert default_evidence["present"] is True
    assert default_evidence["default_occurred"] is True
    assert default_evidence["reason_codes"] == ["insufficient_cash"]
    assert default_evidence["policy_causes"] == ["min_fill_ratio"]
    assert default_evidence["reasons"][0]["required"] == pytest.approx(15000.0)
    assert default_evidence["reasons"][0]["available"] == pytest.approx(10000.0)
    assert "insufficient_cash" in result["summary"]
    assert "min_fill_ratio" in result["summary"]
    assert not any(item["code"] == "default_reason_not_recorded" for item in result["unknowns"])
    # Transfer evidence reconciles the scaled legs (none at fill_ratio=0) with
    # the committed ledger legs (also none); formula/actual stay separate.
    te = result["transfer_evidence"]
    assert te["present"] is True
    assert te["scaled_legs"] == []
    assert te["fill_ratio"] == pytest.approx(0.0)
    assert te["scaled_ledger_reconciliation"]["matches"] is True
    assert result["formula"]["source"] == "transfer_evidence"

    # Scheduled actor + false condition: ticks must not write per-tick events.
    skip_contract = _simple_contract(
        service,
        rule_id="r_skip",
        transfers=[_transfer("user:alice", "user:bob", 5.0)],
        condition=False,
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    events_before = _event_count(skip_contract)
    for _ in range(3):
        with trusted_system_execution():
            service.run_rules(contract_id=skip_contract, actor_id="system:tick")
    assert _event_count(skip_contract) == events_before
    assert _ledger_rows() == []
    skip_explanation = explain_contract(skip_contract, observer="user:alice")
    assert skip_explanation["executions"] == []
    assert skip_explanation["executed_count"] == 0
    assert skip_explanation["actual_totals"]["cash_total"] == 0.0
    assert skip_explanation["claims"]["can_claim_money_arrived"] is False
    assert any(item["code"] == "no_execution_receipt" for item in skip_explanation["unknowns"])
    assert "不能证明已发生支付" in skip_explanation["summary"]
    # A scheduled skip is not even a rule receipt; no forced per-tick explanation exists.
    assert any(item["code"] == "no_execution_receipt" for item in skip_explanation["unknowns"])
    assert skip_explanation["control"]["pending_rules"][0]["condition"]["projection"] == "constant_false"

    # Manual condition-false attempt *does* write one receipt, but still pays 0.
    false_contract = _simple_contract(
        service,
        rule_id="r_false",
        transfers=[_transfer("user:alice", "user:bob", 5.0)],
        condition=False,
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    service.run_rules(contract_id=false_contract, actor_id="user:alice")
    false_events = _rule_event_rows(false_contract)
    assert len(false_events) == 1
    assert false_events[0]["payload"]["evaluated"] is True
    assert false_events[0]["payload"]["executed"] is False
    false_result = explain_contract_execution(false_contract, observer="user:alice", rule_id="r_false")
    assert false_result["execution"]["execution_state"] == "condition_false"
    assert false_result["execution"]["runs_after"] == 0
    assert false_result["actual"]["state"] == "not_attempted"
    assert false_result["formula"]["status"] == "not_incurred"
    assert false_result["claims"]["can_claim_money_arrived"] is False


# ---------------------------------------------------------------------------
# 02: same-amount two legs, retry, next period, rollback
# ---------------------------------------------------------------------------


def test_02_same_amount_two_legs_retry_next_period_and_rollback(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=10000.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()

    # (a) Two identical legs of 5 in one rule: both must survive; no dedupe.
    two_legs = _simple_contract(
        service,
        rule_id="r_two",
        transfers=[
            _transfer("user:payer", "user:payee", 5.0),
            _transfer("user:payer", "user:payee", 5.0),
        ],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer"],
        creator="user:payer",
    )
    service.run_rules(contract_id=two_legs, actor_id="user:payer")
    assert len(_ledger_rows("user:payer")) == 2
    assert len(_ledger_rows("user:payee")) == 2
    assert get_snapshot("user:payer").cash == pytest.approx(9990.0)
    two_explanation = explain_contract_execution(two_legs, observer="user:payer", rule_id="r_two")
    assert two_explanation["actual"]["leg_count"] == 2
    assert two_explanation["actual"]["cash_total"] == pytest.approx(10.0)
    assert [leg["quantity"] for leg in two_explanation["actual"]["legs"]] == [5.0, 5.0]
    assert two_explanation["formula"]["cash_total"] == pytest.approx(10.0)
    assert len(two_explanation["formula"]["legs"]) == 2
    assert two_explanation["changes"] == [
        {"account": "user:payee", "asset_type": "CASH", "symbol": "CASH", "delta": 10.0, "unit": "credit", "entry_count": 2},
        {"account": "user:payer", "asset_type": "CASH", "symbol": "CASH", "delta": -10.0, "unit": "credit", "entry_count": 2},
    ]
    # Retrying a SETTLED once-rule is a no-op: no new events, no new legs.
    events_before_retry = _event_count(two_legs)
    service.run_rules(contract_id=two_legs, actor_id="user:payer")
    assert _event_count(two_legs) == events_before_retry
    assert len(_ledger_rows("user:payer")) == 2

    # (b) Interval rule: immediate first run, retry at the same instant is
    #     blocked (no double pay), next period after 3600s is an independent run.
    interval = _simple_contract(
        service,
        rule_id="r_period",
        transfers=[_transfer("user:payer", "user:payee", 5.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer"],
        creator="user:payer",
        schedule={"type": "interval", "interval_seconds": 3600, "max_runs": 2},
        activate=False,
    )
    env.set_time(T1)
    service.activate_contract(contract_id=interval, actor_id="user:payer")
    service.run_rules(contract_id=interval, actor_id="user:payer")
    first_events = _rule_event_rows(interval)
    assert len(first_events) == 1 and first_events[0]["payload"]["executed"] is True
    first_sid = first_events[0]["payload"]["settlement_event_id"]
    assert get_snapshot("user:payer").cash == pytest.approx(9985.0)
    # retry at the same economic instant -> schedule blocked receipt, no payment
    service.run_rules(contract_id=interval, actor_id="user:payer")
    rows = _rule_event_rows(interval)
    assert len(rows) == 2
    assert rows[1]["payload"]["evaluated"] is False
    assert rows[1]["payload"]["executed"] is False
    assert rows[1]["payload"]["reason"] == "schedule blocked"
    assert rows[1]["payload"]["settlement_event_id"] is None
    assert get_snapshot("user:payer").cash == pytest.approx(9985.0)
    # next period: independent execution with a different settlement id
    env.set_time(T2)
    service.run_rules(contract_id=interval, actor_id="user:payer")
    rows = _rule_event_rows(interval)
    assert len(rows) == 3
    assert rows[2]["payload"]["executed"] is True
    second_sid = rows[2]["payload"]["settlement_event_id"]
    assert second_sid != first_sid
    assert get_snapshot("user:payer").cash == pytest.approx(9980.0)
    assert get_connection().execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE event_id = ?", (first_sid,)
    ).fetchone()[0] == 2
    assert get_connection().execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE event_id = ?", (second_sid,)
    ).fetchone()[0] == 2
    period_explanation = explain_contract(interval, observer="user:payer", as_of=T2)
    assert period_explanation["attempt_count"] == 3
    assert period_explanation["executed_count"] == 2
    assert period_explanation["actual_totals"]["cash_total"] == pytest.approx(10.0)
    assert [item["execution"]["executed"] for item in period_explanation["executions"]] == [True, False, True]
    assert [item["execution"]["run_index"] for item in period_explanation["executions"]] == [1, None, 2]
    assert period_explanation["executions"][1]["actual"]["state"] == "not_attempted"
    run2 = explain_contract_execution(interval, observer="user:payer", rule_id="r_period", run_index=2)
    assert run2["execution"]["run_index"] == 2
    assert run2["execution"]["runs_before"] == 1
    assert run2["execution"]["runs_after"] == 2
    assert datetime.fromisoformat(
        run2["execution"]["executed_at"].replace("Z", "+00:00")
    ) == datetime.fromisoformat(T2)
    assert run2["target"]["settlement_event_id"] == second_sid
    assert run2["actual"]["cash_total"] == pytest.approx(5.0)
    assert run2["settlement"]["contract_status_current"] == "SETTLED"

    # (c) Rollback: an outer transaction rollback leaves no receipt, no legs,
    #     no run; a later retry executes once and its business explanation
    #     matches a control contract executed normally.
    env.set_time(T3)
    rollback_contract = _simple_contract(
        service,
        rule_id="r_rb",
        transfers=[_transfer("user:payer", "user:payee", 7.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer"],
        creator="user:payer",
        activate=False,
    )
    service.activate_contract(contract_id=rollback_contract, actor_id="user:payer")
    # NOTE: activate was outside the outer rollback on purpose; only the run is rolled back.
    events_before = _event_count(rollback_contract)
    ledger_before = len(_ledger_rows("user:payer"))
    with pytest.raises(RuntimeError, match="outer rollback"):
        with transaction():
            service.run_rules(contract_id=rollback_contract, actor_id="user:payer")
            raise RuntimeError("outer rollback")
    assert _event_count(rollback_contract) == events_before
    assert len(_ledger_rows("user:payer")) == ledger_before
    assert get_connection().execute(
        "SELECT rule_state_json, status FROM contracts WHERE contract_id = ?", (rollback_contract,)
    ).fetchone()["rule_state_json"] in (None, "", "{}")
    rolled_back = explain_contract(rollback_contract, observer="user:payer", as_of=T3)
    assert rolled_back["executions"] == []
    assert rolled_back["claims"]["can_claim_money_arrived"] is False
    assert any(item["code"] == "no_execution_receipt" for item in rolled_back["unknowns"])
    assert get_connection().execute(
        "SELECT status FROM contracts WHERE contract_id = ?", (rollback_contract,)
    ).fetchone()["status"] == "ACTIVE"
    # Retry after rollback: one execution, exactly one pair of legs.
    service.run_rules(contract_id=rollback_contract, actor_id="user:payer")
    retry_events = _rule_event_rows(rollback_contract)
    assert len(retry_events) == 1 and retry_events[0]["payload"]["executed"] is True
    retry_sid = retry_events[0]["payload"]["settlement_event_id"]
    assert get_connection().execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE event_id = ?", (retry_sid,)
    ).fetchone()[0] == 2
    rollback_explanation = explain_contract_execution(
        rollback_contract, observer="user:payer", rule_id="r_rb"
    )
    # Control contract in the same shape, executed normally.
    control_contract = _simple_contract(
        service,
        rule_id="r_rb",
        transfers=[_transfer("user:payer", "user:payee", 7.0)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer"],
        creator="user:payer",
        activate=False,
    )
    env.set_time(T3)
    service.activate_contract(contract_id=control_contract, actor_id="user:payer")
    service.run_rules(contract_id=control_contract, actor_id="user:payer")
    control_explanation = explain_contract_execution(
        control_contract, observer="user:payer", rule_id="r_rb"
    )
    assert _business_view(rollback_explanation) == _business_view(control_explanation)


# ---------------------------------------------------------------------------
# 03: historical terms version, read constraints, old-archive degradation
# ---------------------------------------------------------------------------


def test_03_historical_clause_version_read_values_and_archive_degradation(env):
    """03: look back after balance changes and a newer clause version.

    Current contracts.py only permits AMEND while DRAFT/SIGNED, so v2 is
    approved before activation; v1 remains the creation snapshot and is the
    only version visible at an earlier cutoff.  The executed run uses v2.
    """
    room = env.new_room()
    env.set_time(T0)
    create_account("user:alice", owner_type="user", initial_cash=10000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _service()
    t_amend = "2026-03-01T00:30:00+00:00"

    v1_rules = [
        _rule(
            "r1",
            [_transfer("user:alice", "user:bob", 50.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 500},
        ),
        _rule(
            "r2",
            [_transfer("user:alice", "user:bob", 50.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 100},
            schedule={"type": "interval", "interval_seconds": 3600, "max_runs": 1, "first_run": "after_interval"},
        ),
    ]
    contract_id = _create_contract(
        service,
        title="two-rule versioned",
        rules=v1_rules,
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
        activate=False,
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")

    # A second clause version while still SIGNED.  Both parties approve, so the
    # engine saves v2 and records proposal/approval events.
    env.set_time(t_amend)
    v2_rules = [
        _rule(
            "r1",
            [_transfer("user:alice", "user:bob", 50.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 550},
        ),
        _rule(
            "r2",
            [_transfer("user:alice", "user:bob", 60.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 400},
            schedule={"type": "interval", "interval_seconds": 3600, "max_runs": 1, "first_run": "after_interval"},
        ),
    ]
    proposal_id = service.create_proposal(
        contract_id=contract_id,
        proposal_type="AMEND",
        proposer="user:alice",
        details={"terms": {"rules": v2_rules}},
    )
    first_approval = service.approve_proposal(
        contract_id=contract_id, proposal_id=proposal_id, approver="user:alice"
    )
    second_approval = service.approve_proposal(
        contract_id=contract_id, proposal_id=proposal_id, approver="user:bob"
    )
    assert first_approval["applied"] is False
    assert second_approval["applied"] is True
    from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row

    assert json.loads(get_contract_row(contract_id).terms_json)["rules"][0]["condition"]["right"] == 550
    assert json.loads(get_contract_row(contract_id).terms_json)["rules"][1]["condition"]["right"] == 400

    # Cutoff before the amendment: only the creation snapshot v1 is visible.
    at_t0 = explain_contract(contract_id, observer="user:alice", as_of=T0)
    assert at_t0["terms"]["selected"]["status"] == "proven"
    assert at_t0["terms"]["selected"]["version"] == "derived:1"
    assert at_t0["terms"]["selected"]["terms"]["rules"][0]["condition"]["right"] == 500
    assert len(at_t0["terms"]["versions"]) == 1

    # Balance change before the run, then execute at T1 with v2.
    env.set_time(T1)
    spend_cash(account_id="user:alice", amount=400.0, event_id="external-spend-1")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:alice").cash == pytest.approx(9550.0)
    assert get_snapshot("user:bob").cash == pytest.approx(50.0)

    baseline = explain_contract_execution(contract_id, observer="user:alice", rule_id="r1", as_of=T1)
    assert baseline["terms"]["status"] == "proven"
    assert baseline["terms"]["version"] == "derived:2"
    assert baseline["terms"]["rule"]["condition"]["right"] == 550
    condition = baseline["condition"]
    assert condition["result"] is True
    assert condition["read_refs"] == ["cash:user:alice"]
    assert condition["evidence_status"] == "recorded"
    assert condition["readings"][0]["ref"] == "cash:user:alice"
    # Recorded at execution: 10000 - 400 = 9600 before r1 paid 50.
    assert condition["readings"][0]["value"] == pytest.approx(9600.0)
    assert condition["readings"][0]["value_status"] == "recorded"
    assert condition["read_constraints"] == []
    comparison = condition["recorded_comparisons"][0]
    assert comparison["left_value"] == pytest.approx(9600.0)
    assert comparison["right_value"] == 550
    assert comparison["result"] is True
    assert not any(item["code"] == "variable_reads_not_recorded" for item in baseline["unknowns"])
    assert baseline["formula"]["cash_total"] == pytest.approx(50.0)
    assert baseline["actual"]["cash_total"] == pytest.approx(50.0)
    assert baseline["claims"]["can_claim_formula_obligation_paid_in_full"] is True

    # Versioned pending rules at T1: v2 is in force; r2 waits until T1+3600.
    at_t1 = explain_contract(contract_id, observer="user:alice", as_of=T1)
    assert at_t1["terms"]["selected"]["version"] == "derived:2"
    assert len(at_t1["terms"]["versions"]) == 2
    assert at_t1["pending_rules"][0]["condition"]["expression"]["right"] == 400

    # Modify the live balance again, then look back at the already-executed r1:
    # the clause threshold and recorded read stay at the executed-time values
    # (current 9450 balance is not used).
    env.set_time(T2)
    spend_cash(account_id="user:alice", amount=100.0, event_id="external-spend-2")
    assert get_snapshot("user:alice").cash == pytest.approx(9450.0)
    after_changes = explain_contract_execution(
        contract_id, observer="user:alice", rule_id="r1", as_of=T2
    )
    assert after_changes["terms"]["version"] == "derived:2"
    assert after_changes["terms"]["rule"]["condition"]["right"] == 550
    assert after_changes["condition"]["readings"][0]["value"] == pytest.approx(9600.0)
    assert after_changes["condition"]["read_constraints"] == []
    assert after_changes["condition"]["recorded_comparisons"] == condition["recorded_comparisons"]
    assert after_changes["formula"]["cash_total"] == pytest.approx(50.0)
    assert after_changes["actual"]["cash_total"] == pytest.approx(50.0)
    assert _business_view(after_changes)["condition"] == _business_view(baseline)["condition"]

    # r2 executes at T3 (due at T2, threshold 400, transfer 60) under v2.
    env.set_time(T3)
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    r2_explanation = explain_contract_execution(
        contract_id, observer="user:alice", rule_id="r2", run_index=1, as_of=T3
    )
    assert r2_explanation["terms"]["version"] == "derived:2"
    assert r2_explanation["terms"]["rule"]["condition"]["right"] == 400
    assert r2_explanation["formula"]["cash_total"] == pytest.approx(60.0)
    assert r2_explanation["actual"]["cash_total"] == pytest.approx(60.0)
    # r2 was evaluated at 9450 (10000 - 400 - 50 - 100); threshold 400.
    assert r2_explanation["condition"]["readings"][0]["value"] == pytest.approx(9450.0)
    assert r2_explanation["condition"]["readings"][0]["value_status"] == "recorded"
    assert r2_explanation["condition"]["read_constraints"] == []
    assert r2_explanation["condition"]["recorded_comparisons"][0]["left_value"] == pytest.approx(9450.0)
    assert r2_explanation["condition"]["recorded_comparisons"][0]["right_value"] == 400
    # r1 still reads v2 after the later run.
    r1_after_r2 = explain_contract_execution(
        contract_id, observer="user:alice", rule_id="r1", run_index=1, as_of=T3
    )
    assert r1_after_r2["terms"]["version"] == "derived:2"
    assert r1_after_r2["terms"]["rule"]["condition"]["right"] == 550
    assert r1_after_r2["condition"]["readings"][0]["value"] == pytest.approx(9600.0)
    assert r1_after_r2["condition"]["read_constraints"] == []

    # --- Old-archive degradation: a direct update_contract_terms emits no
    # event.  The executed-time clause version becomes unprovable; amounts
    # proven by the execution path (full fill) remain, but thresholds/reads are
    # explicitly degraded and no constraint may be invented.
    bob_before_direct = get_snapshot("user:bob").cash
    direct = _simple_contract(
        service,
        rule_id="r_direct",
        transfers=[_transfer("user:alice", "user:bob", 10.0)],
        condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 300},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
        activate=False,
    )
    v2_direct = [
        _rule(
            "r_direct",
            [_transfer("user:alice", "user:bob", 99.0)],
            condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 1},
        )
    ]
    service.update_contract_terms(contract_id=direct, terms={"rules": v2_direct}, actor_id="user:alice")
    env.set_time(T4)
    service.activate_contract(contract_id=direct, actor_id="user:alice")
    service.run_rules(contract_id=direct, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(bob_before_direct + 99.0)
    degraded = explain_contract_execution(direct, observer="user:alice", rule_id="r_direct", as_of=T4)
    assert degraded["terms"]["status"] == "ambiguous"
    assert degraded["terms"]["rule"] is None
    assert degraded["terms"]["timeline_status"] == "unlogged_change"
    assert degraded["condition"]["expression"] is None
    assert degraded["condition"]["result"] is True  # event still proves the branch
    assert degraded["condition"]["read_constraints"] == []
    # Recorded condition reads survive even when the clause version is
    # unverifiable: alice had 9390 before this execution.
    assert degraded["condition"]["evidence_status"] == "recorded"
    assert degraded["condition"]["readings"][0]["value"] == pytest.approx(9390.0)
    assert not any(item["code"] == "variable_reads_not_recorded" for item in degraded["unknowns"])
    assert any(item["code"] == "terms_version_unverified" for item in degraded["unknowns"])
    assert degraded["coverage"]["degraded"] is True
    assert degraded["coverage"]["complete"] is False
    # Full-fill execution path still proves the resulting amount (99), but not
    # the historical expression/threshold that produced it.
    assert degraded["actual"]["cash_total"] == pytest.approx(99.0)
    assert degraded["formula"]["cash_total"] == pytest.approx(99.0)
    assert degraded["formula"]["source"] == "transfer_evidence"
    assert degraded["transfer_evidence"]["present"] is True
    assert degraded["transfer_evidence"]["scaled_ledger_reconciliation"]["matches"] is True

    # --- Missing CONTRACT_CREATED snapshot (old archive): same degradation.
    old = _simple_contract(
        service,
        rule_id="r_old",
        transfers=[_transfer("user:alice", "user:bob", 11.0)],
        condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 300},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    env.set_time(T5)
    service.run_rules(contract_id=old, actor_id="user:alice")
    conn = get_connection()
    with conn:
        conn.execute(
            "DELETE FROM events WHERE contract_id = ? AND event_type LIKE '%CONTRACT_CREATED%'",
            (old,),
        )
    old_explanation = explain_contract_execution(old, observer="user:alice", rule_id="r_old", as_of=T5)
    assert old_explanation["terms"]["status"] == "ambiguous"
    assert old_explanation["terms"]["timeline_status"] == "no_created_snapshot"
    assert old_explanation["condition"]["read_constraints"] == []
    assert old_explanation["condition"]["evidence_status"] == "recorded"
    assert old_explanation["condition"]["readings"][0]["value"] == pytest.approx(9291.0)
    assert any(item["code"] == "terms_version_unverified" for item in old_explanation["unknowns"])
    assert old_explanation["actual"]["cash_total"] == pytest.approx(11.0)
    assert old_explanation["formula"]["cash_total"] == pytest.approx(11.0)
    assert old_explanation["formula"]["source"] == "transfer_evidence"
    assert not any(item["code"] == "variable_reads_not_recorded" for item in old_explanation["unknowns"])
    assert old_explanation["coverage"]["degraded"] is True

# ---------------------------------------------------------------------------
# 04: pool 12/16/19/20/28 -> guarantee 4/4/1/0/0; formula gap vs debt
# ---------------------------------------------------------------------------


def test_04_pool_formula_12_16_19_20_28_and_independent_debt(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    cases = [
        (12.0, 12.0, 4.0, 16.0),
        (16.0, 16.0, 4.0, 20.0),
        (19.0, 19.0, 1.0, 20.0),
        (20.0, 20.0, 0.0, 20.0),
        (28.0, 20.0, 0.0, 20.0),
    ]
    for pool, main, guarantee, seller_total in cases:
        expected_gap = 20.0 - seller_total
        tag = str(int(pool))
        # The observer is the controller of both paying accounts:
        # ``user:actor`` owns its own account and controls ``project:actor``
        # (``project:<name>`` -> ``user:<name>`` in account_authority).  This
        # keeps the real project-account payment path while giving the
        # observer read authority over the recorded cash readings/availability
        # (evidence redaction specifically withholds those from non-owners).
        pool_account = f"user:actor{tag}"
        guarantor = f"project:actor{tag}"
        seller = f"external:seller{tag}"
        actor = pool_account
        create_account(pool_account, owner_type="user", initial_cash=pool)
        create_account(guarantor, owner_type="project", initial_cash=4.0)
        # ensure the seller account exists so the ledger can be audited
        create_account(seller, owner_type="external", initial_cash=0.0)
        main_expr = {"op": "min", "args": [20, {"var": f"cash:{pool_account}"}]}
        guarantee_expr = {
            "op": "min",
            "args": [
                4,
                {
                    "op": "max",
                    "args": [
                        0,
                        {
                            "op": "sub",
                            "args": [20, {"var": f"cash:{pool_account}"}],
                        },
                    ],
                },
            ],
        }
        contract = _simple_contract(
            service,
            rule_id="r_pool",
            transfers=[
                _transfer(pool_account, seller, {"expr": main_expr}),
                _transfer(guarantor, seller, {"expr": guarantee_expr}),
            ],
            parties=[pool_account, guarantor, seller],
            required_signers=[actor],
            creator=actor,
            default_policy={"params": {"min_fill_ratio": 1.0}},
            title=f"pool {tag}",
        )
        service.run_rules(contract_id=contract, actor_id=actor)
        from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row

        row = get_contract_row(contract)
        assert row is not None
        assert row.status == "SETTLED", f"pool {pool}: status {row.status}"
        result = explain_contract_execution(
            contract,
            observer=actor,
            rule_id="r_pool",
            target_amount=20.0,
        )
        assert result["actual"]["state"] == "paid"
        assert result["actual"]["cash_total"] == pytest.approx(seller_total)
        # Actual paid legs from each payer (preserve zero guarantee legs as absent).
        paid_by_from = {}
        for leg in result["actual"]["legs"]:
            paid_by_from[leg["from"]] = paid_by_from.get(leg["from"], 0.0) + leg["quantity"]
        assert paid_by_from.get(pool_account, 0.0) == pytest.approx(main)
        assert paid_by_from.get(guarantor, 0.0) == pytest.approx(guarantee)
        assert get_snapshot(pool_account).cash == pytest.approx(pool - main)
        assert get_snapshot(guarantor).cash == pytest.approx(4.0 - guarantee)
        assert get_snapshot(seller).cash == pytest.approx(seller_total)
        # Formula obligations come from the recorded quantity reads/availability
        # (not from re-evaluating the expression against the now-zero pool).
        assert result["formula"]["status"] == "known"
        assert result["formula"]["source"] == "transfer_evidence"
        assert result["formula"]["cash_total"] == pytest.approx(seller_total)
        formula_by_from = {
            leg["from"]: leg["formula_quantity"]
            for leg in result["formula"]["legs"]
        }
        assert formula_by_from[pool_account] == pytest.approx(main)
        assert formula_by_from[guarantor] == pytest.approx(guarantee)
        te = result["transfer_evidence"]
        assert te["present"] is True
        assert len(te["quantity_reads"]) == 2
        for quantity_read in te["quantity_reads"]:
            reads = quantity_read["reads"]
            assert reads and reads[0]["ref"] == f"cash:{pool_account}"
            assert reads[0]["value"] == pytest.approx(pool)
        # scaled_legs (pre-ledger) reconcile with the committed ledger legs.
        assert te["scaled_ledger_reconciliation"]["matches"] is True
        assert sum(
            item["quantity"] for item in te["scaled_legs"] if item["asset_type"] == "CASH"
        ) == pytest.approx(seller_total)
        assert result["default_evidence"]["present"] is True
        assert result["default_evidence"]["default_occurred"] is False
        assert result["default_evidence"]["reason_codes"] == []
        assert result["settlement"]["contract_status_current"] == "SETTLED"
        assert result["claims"]["can_claim_formula_obligation_paid_in_full"] is True
        # Target 20 is a caller-stated goal, not a clause or a debt.
        target = result["obligations"]["target"]
        assert target["amount"] == 20.0
        assert target["source"] == "caller_stated_goal"
        assert target["formula_gap"] == pytest.approx(expected_gap)
        assert target["actual_gap"] == pytest.approx(expected_gap)
        # Independent debt / still-owed are never inferred from the formula gap.
        assert result["obligations"]["independent_debt"]["status"] == "unknown"
        assert result["obligations"]["independent_debt"]["amount"] is None
        assert result["obligations"]["still_owed"]["status"] == "not_determined"
        assert result["obligations"]["still_owed"]["amount"] is None
        assert result["claims"]["can_claim_still_owed"] is False
        # No "still owes 4" assertion anywhere in the summary.
        assert "仍欠" not in result["summary"]
        assert any(item["code"] == "independent_debt_not_modeled" for item in result["unknowns"])
        # Recorded reads mean the old "variable reads not recorded" unknown no
        # longer applies; the pool's current balance is not used for history.
        assert not any(item["code"] == "variable_reads_not_recorded" for item in result["unknowns"])
        assert result["condition"]["evidence_status"] == "recorded"
        assert result["coverage"]["full_historical_evidence"] is True
        assert result["condition"]["result"] is True
        assert result["formula"]["fill_ratio"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Bluegold helpers (service layer; real contracts, ledger and rights)
# ---------------------------------------------------------------------------


def _play_bluegold(env, *, outcome: str = "B"):
    """Run one bluegold branch at the service layer and return its state."""

    from ifrontier.services import bluegold as bg

    room = env.new_room()
    env.set_time(D1)
    scenario = bg.BlueGoldScenarioService()
    start_state = scenario.start(
        now=D1,
        external_outcome=outcome,
        customer_offer=bg.DEFAULT_CUSTOMER_OFFER,
    )
    contracts = _service()
    info_id = start_state["contracts"]["info"]
    contracts.sign_contract(contract_id=info_id, signer="user:bluegold")
    contracts.activate_contract(contract_id=info_id, actor_id="user:bluegold")
    contracts.run_rules(contract_id=info_id, actor_id="user:bluegold")
    env.set_time(D2_12)
    resolved = scenario.resolve_external(now=D2_12)
    env.set_time(D2_15)
    for key in ("repayment", "closing"):
        cid = resolved["contracts"].get(key)
        if cid:
            contracts.sign_contract(contract_id=cid, signer="user:bluegold")
            contracts.activate_contract(contract_id=cid, actor_id="user:bluegold")
    closing_id = resolved["contracts"].get("closing")
    if closing_id:
        contracts.run_rules(contract_id=closing_id, actor_id="user:bluegold")
    env.set_time(D3_12)
    final = scenario.next_day(now=D3_12)
    return {"room": room, "start": start_state, "resolved": resolved, "final": final}


# ---------------------------------------------------------------------------
# 05: bank same actual flow, different comparison starting points, no writes
# ---------------------------------------------------------------------------


def test_05_bank_same_flows_different_comparison_start_points_no_writes(env):
    run = _play_bluegold(env, outcome="B")
    room = run["room"]
    with env.use(room):
        env.set_time(D3_12)
        before = _fingerprint()
        actual = explain_account_period("project:bank", observer="project:bank")
        assert actual["status"] == "ok"
        cash_change = next(
            item for item in actual["changes"] if item["asset_type"] == "CASH" and item["symbol"] == "CASH"
        )
        # Actual flow: 22 -> 21 (-1 info) -> 1 (-18 loan, -2 fee) -> 21 (+20 repayment)
        assert cash_change["delta"] == pytest.approx(-10000.0)
        assert cash_change["inflow"] == pytest.approx(200000.0)
        assert cash_change["outflow"] == pytest.approx(210000.0)
        assert cash_change["entry_count"] == 4
        assert len(actual["flows"]) == 3
        flows = actual["flows"]
        assert [flow["delta_cash"] for flow in flows] == [
            pytest.approx(-10000.0),
            pytest.approx(-200000.0),
            pytest.approx(200000.0),
        ]
        assert [flow["balance_after_cash"] for flow in flows] == [
            pytest.approx(210000.0),
            pytest.approx(10000.0),
            pytest.approx(210000.0),
        ]
        assert actual["reconciliation"]["cash_closing"] == pytest.approx(210000.0)
        assert actual["reconciliation"]["cash_opening_implied"] == pytest.approx(220000.0)
        assert actual["reconciliation"]["cash_delta_period"] == pytest.approx(-10000.0)
        assert actual["reconciliation"]["cash_identity_holds"] is True
        # No system occupancy model -> no gap claim.
        assert actual["liquidity"]["status"] == "unknown"
        assert actual["liquidity"]["gap_vs_next_payment"] is None
        assert actual["liquidity"]["model_available"] is False
        assert actual["coverage"]["ledger_reconciliation_complete"] is True
        assert actual["coverage"]["complete"] is False
        assert "occupancy_evidence" in actual["coverage"]["missing"]
        assert actual["obligations"]["independent_debt"]["status"] == "unknown"

        baselines = [
            {
                "label": "开局不买情报，项目流产（旧项目损失 4 万）",
                "starting_point": "before_info_fee",
                "opening_cash": 220000.0,
                "flows": [{"label": "旧项目损失", "delta": -40000.0}],
                "assumptions": ["期初 22 万；不买情报、不放款；项目流产后旧项目损失 4 万；无其他变化。"],
            },
            {
                "label": "已付情报费后放弃放款",
                "starting_point": "after_info_fee",
                "opening_cash": 210000.0,
                "flows": [{"label": "旧项目损失", "delta": -40000.0}],
                "assumptions": ["情报费 1 万已不可退；从当前 21 万出发；项目流产后旧项目损失 4 万。"],
            },
            {
                "label": "已付情报费，另有银行救活项目（替代资金）",
                "starting_point": "after_info_fee",
                "opening_cash": 210000.0,
                "flows": [],
                "assumptions": ["情报费已付；替代银行出资本金使项目成功；本银行不出资也不承担旧项目损失。"],
            },
        ]
        comparison = compare_account_paths(
            "project:bank", observer="project:bank", baselines=baselines
        )
        assert comparison["explanation"] == "account_comparison"
        assert comparison["comparison"]["writes_ledger"] is False
        assert comparison["comparison"]["actual"]["cash_delta_period"] == pytest.approx(-10000.0)
        assert comparison["comparison"]["actual"]["cash_ending"] == pytest.approx(210000.0)
        entries = comparison["comparison"]["baselines"]
        assert [item["ending_cash"] for item in entries] == [
            pytest.approx(180000.0),
            pytest.approx(170000.0),
            pytest.approx(210000.0),
        ]
        # "actual - baseline": success path ending 21 vs abandon 18/17/21.
        assert [item["actual_advantage_vs_baseline"] for item in entries] == [
            pytest.approx(30000.0),
            pytest.approx(40000.0),
            pytest.approx(0.0),
        ]
        assert [item["difference_vs_actual_ending"] for item in entries] == [
            pytest.approx(-30000.0),
            pytest.approx(-40000.0),
            pytest.approx(0.0),
        ]
        assert all(item["is_hypothetical"] and item["writes_ledger"] is False for item in entries)
        assert "假设" in comparison["summary"] and "不写账" in comparison["summary"]
        # Repeated comparison is identical and does not write.
        comparison_again = compare_account_paths(
            "project:bank", observer="project:bank", baselines=baselines
        )
        assert comparison == comparison_again
        # Changing the comparison starting point changes the counterfactual,
        # never the actual flow.
        assert comparison["reconciliation"]["cash_closing"] == pytest.approx(210000.0)
        assert comparison["reconciliation"]["cash_delta_period"] == pytest.approx(-10000.0)
        # Bluegold private bank review matches the actual net flow; old-project
        # risk appears only in private material, not in public history.
        bank_review = explain_role_review("bank", observer="user:bank")
        assert bank_review["status"] == "ok"
        assert bank_review["outcome"]["cash_delta"] == pytest.approx(-10000.0)
        assert bank_review["changes"][0]["delta"] == pytest.approx(-10000.0)
        assert "旧项目" in bank_review["summary"]
        assert "4 万" in bank_review["summary"] or "四万" in bank_review["summary"]
        public = explain_public_history(as_of=D3_12)
        assert "旧项目" not in json.dumps(public, ensure_ascii=False)
        assert "4 万" not in json.dumps(public, ensure_ascii=False)
        # Ledger and account are unchanged by every explanation/comparison read.
        assert _fingerprint() == before
        assert get_snapshot("project:bank").cash == pytest.approx(210000.0)
        assert sum(row["delta"] for row in _ledger_rows("project:bank") if row["asset_type"] == "CASH") == pytest.approx(-10000.0)


# ---------------------------------------------------------------------------
# 06: two worlds differing only in undisclosed old-project loss
# ---------------------------------------------------------------------------


def test_06_undisclosed_old_project_loss_public_same_private_diff(env):
    from ifrontier.services import bluegold as bg

    # World A: old-project loss 4 万.  World B: only that hidden amount changes
    # (to 6 万); public branch/inputs/texts are identical.
    env.monkeypatch.setattr(bg, "OLD_PROJECT_LOSS", bg.credits(4))
    run_a = _play_bluegold(env, outcome="C")
    room_a = run_a["room"]
    env.monkeypatch.setattr(bg, "OLD_PROJECT_LOSS", bg.credits(6))
    run_b = _play_bluegold(env, outcome="C")
    room_b = run_b["room"]

    with env.use(room_a):
        pub_a = explain_public_history(as_of=D3_12)
        bank_a = explain_role_review("bank", observer="user:bank")
        old_loss_a = _ledger_rows("external:old_project")
        raw_public_a = _strip_ids(
            bg.BlueGoldScenarioService().get_public_chronicle()["entries"]
        )
        bank_cash_a = get_snapshot("project:bank").cash
    with env.use(room_b):
        pub_b = explain_public_history(as_of=D3_12)
        bank_b = explain_role_review("bank", observer="user:bank")
        old_loss_b = _ledger_rows("external:old_project")
        raw_public_b = _strip_ids(
            bg.BlueGoldScenarioService().get_public_chronicle()["entries"]
        )
        bank_cash_b = get_snapshot("project:bank").cash

    # Public summary, order, entry count, performance hints and model input
    # are identical: only explicit public entries are used.
    assert pub_a == pub_b
    assert pub_a["entries"] == pub_b["entries"]
    assert pub_a["entry_count"] == pub_b["entry_count"] == 4
    assert pub_a["sequence"] == pub_b["sequence"]
    assert pub_a["performance_hints"] == pub_b["performance_hints"]
    assert pub_a["model_input"] == pub_b["model_input"]
    assert raw_public_a == raw_public_b
    assert "旧项目" not in json.dumps(pub_a, ensure_ascii=False)
    assert "4 万" not in json.dumps(pub_b, ensure_ascii=False)
    assert "6 万" not in json.dumps(pub_b, ensure_ascii=False)

    # The old-project loss is real, private, and differs between the worlds.
    assert [row["delta"] for row in old_loss_a] == [pytest.approx(40000.0)]
    assert [row["delta"] for row in old_loss_b] == [pytest.approx(60000.0)]
    assert bank_cash_a == pytest.approx(170000.0)  # 22 - 1 info - 4 old loss
    assert bank_cash_b == pytest.approx(150000.0)  # 22 - 1 info - 6 old loss

    # Authorised bank explanations differ (private cash delta / review / ledger).
    assert bank_a["outcome"]["cash_delta"] == pytest.approx(-50000.0)
    assert bank_b["outcome"]["cash_delta"] == pytest.approx(-70000.0)
    assert bank_a["changes"][0]["delta"] == pytest.approx(-50000.0)
    assert bank_b["changes"][0]["delta"] == pytest.approx(-70000.0)
    assert bank_a["summary"] != bank_b["summary"]
    # The private bank review now derives the old-project loss from the actual
    # settlement receipt, so the hidden 6 万 matches the ledger and private
    # brief; public output above still did not reveal it.
    assert "旧项目外部损失 6 万" in bank_b["summary"]
    assert "旧项目外部损失 4 万" not in bank_b["summary"]
    assert "旧项目外部损失 4 万" in bank_a["summary"]
    assert bank_b["outcome"]["old_project_loss_paid"] is True
    assert old_loss_b[0]["delta"] == pytest.approx(60000.0)


# ---------------------------------------------------------------------------
# 07: public-history cutoff / corrections (partial) + strict public defaults
# ---------------------------------------------------------------------------


def test_07_public_history_cutoff_and_strict_public_defaults(env):
    from ifrontier.services.bluegold import SCENARIO_KEY, BlueGoldScenarioService

    room = env.new_room()
    conn = get_connection()
    state = {
        "scenario_id": "cutoff-world",
        "chronicle": [
            {"seq": 1, "at": T1, "kind": "notice", "text": "公开原说法", "public": True},
            {"seq": 2, "at": T2, "kind": "correction", "text": "公开更正", "public": True},
            {"seq": 3, "at": T2, "kind": "secret", "text": "隐藏条目", "public": False},
            {"seq": 4, "at": T2, "kind": "legacy", "text": "未标记旧条目"},
            {"seq": 5, "at": T3, "kind": "future", "text": "未来公开条目", "public": True},
        ],
    }
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO game_meta(key, value) VALUES (?, ?)",
            (SCENARIO_KEY, json.dumps(state, ensure_ascii=False)),
        )

    # 07 partial: at T1 only the original public statement exists; at T2 the
    # correction is visible; future T3 is hidden.  Public history preserves
    # order, distinguishes original vs later correction by at/seq, and never
    # exposes the private entry or the unflagged legacy entry.
    at_t1 = explain_public_history(as_of=T1)
    assert [entry["text"] for entry in at_t1["entries"]] == ["公开原说法"]
    at_t2 = explain_public_history(as_of=T2)
    assert [entry["text"] for entry in at_t2["entries"]] == ["公开原说法", "公开更正"]
    at_final = explain_public_history()
    assert [entry["text"] for entry in at_final["entries"]] == ["公开原说法", "公开更正", "未来公开条目"]
    blob = json.dumps(at_t2, ensure_ascii=False)
    assert "隐藏条目" not in blob and "未标记旧条目" not in blob and "未来公开条目" not in blob
    assert "hidden" not in blob

    # The legacy "missing public flag defaults open" issue was fixed upstream
    # (bluegold commit 2e81139 "secure closing/repayment coupling, next-day
    # boundary and crash recovery").  This regression test pins the strict
    # behaviour: an entry without an explicit public=True is excluded, and the
    # write helper defaults public=False.
    raw_public = BlueGoldScenarioService().get_public_chronicle()
    raw_texts = [entry["text"] for entry in raw_public["entries"]]
    assert raw_texts == ["公开原说法", "公开更正", "未来公开条目"]
    assert "未标记旧条目" not in raw_texts
    assert "隐藏条目" not in raw_texts
    # The write helper now defaults public=False.
    helper_entries: list = []
    BlueGoldScenarioService._chronicle(
        helper_entries,
        at=datetime.fromisoformat(T1),
        kind="helper",
        text="helper new entry",
    )
    assert helper_entries[0]["public"] is False
    # Our public view is strict: missing flag is not public.
    assert "未标记旧条目" not in [entry["text"] for entry in at_final["entries"]]
    # No internal news ids / host inputs / private reviews in public output.
    blob_final = json.dumps(at_final, ensure_ascii=False)
    for forbidden in ("news_card_id", "news_variant_id", "warn", "decision", "initial_balances", "review_text"):
        assert forbidden not in blob_final


# ---------------------------------------------------------------------------
# 08: same economic structure under different names; no usage claim
# ---------------------------------------------------------------------------


def test_08_same_structure_different_names_no_usage_claim(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    create_account("user:owner", owner_type="user", initial_cash=10000.0)
    create_account("user:buyer", owner_type="user", initial_cash=10000.0)
    create_account("user:issuer", owner_type="user", initial_cash=0.0)
    expiry = datetime.fromisoformat(T0) + timedelta(hours=2)
    credentials = [
        ("right:berth", "泊位交割", "泊位使用权", "subject:berth"),
        ("right:compute", "算力预约", "算力时段", "subject:compute"),
        ("right:fictional", "虚构权利", "虚构凭证", "subject:fictional"),
    ]
    results = []
    for credential_id, title, memo, subject in credentials:
        rights_service.issue_credential(
            credential_id=credential_id,
            kind="TRANSFERABLE_RIGHT",
            issuer_id="user:issuer",
            holder_id="user:owner",
            subject_id=subject,
            event_id=f"issue:{credential_id}",
            expires_at=expiry,
            now=T0,
        )
        cid = _simple_contract(
            service,
            rule_id="r1",
            transfers=[
                _transfer("user:buyer", "user:owner", 100.0),
                _transfer("user:owner", "user:buyer", 1.0, asset_type="RIGHT", symbol=credential_id),
            ],
            parties=["user:owner", "user:buyer"],
            # Every payer's controller must sign the contract (auth-debit P0).
            required_signers=["user:owner", "user:buyer"],
            creator="user:owner",
            title=title,
            memo=memo,
        )
        # Wait for the creator's own role: buyer is not required signer.
        service.run_rules(contract_id=cid, actor_id="user:owner")
        result = explain_contract_execution(cid, observer="user:owner", rule_id="r1")
        results.append((credential_id, title, memo, cid, result))

    views = []
    for credential_id, title, memo, cid, result in results:
        # Product/title names must not appear in the economic explanation.
        assert title not in result["summary"]
        assert memo not in result["summary"]
        assert "已开航" not in result["summary"]
        assert "已使用" not in result["summary"] or "不能" in result["summary"] or "不" in result["summary"]
        assert result["claims"]["can_claim_right_used"] is False
        assert result["claims"]["can_claim_rights_transferred"] is True
        assert result["rights"]["usage"]["used_events"] == []
        assert any(item["code"] == "right_use_not_evidenced" for item in result["unknowns"])
        assert result["recorded_claims"]["title"] == title
        # Normalize the one credential id and compare the economic structure.
        normalized = json.loads(
            json.dumps(_business_view(result), ensure_ascii=False).replace(credential_id, "<credential>")
        )
        views.append(normalized)
    assert views[0] == views[1] == views[2]
    assert get_snapshot("user:owner").cash == pytest.approx(10300.0)
    assert get_snapshot("user:buyer").cash == pytest.approx(9700.0)
    orm = []
    for credential_id, _title, _memo, _cid, _result in results:
        rows = get_connection().execute(
            "SELECT holder_id, status, version FROM rights WHERE credential_id = ?", (credential_id,)
        ).fetchone()
        orm.append((str(rows["holder_id"]), str(rows["status"]), int(rows["version"])))
    assert orm == [("user:buyer", "ACTIVE", 2)] * 3


# ---------------------------------------------------------------------------
# 09: same cash flow, different control and expiry; control evidence fallback
# ---------------------------------------------------------------------------


def test_09_same_cash_flow_different_control_and_expiry_fallback(env):
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    for account, cash in (
        ("user:owner", 10000.0),
        ("user:recipient", 0.0),
        ("user:buyer", 0.0),
        ("user:issuer", 0.0),
    ):
        create_account(account, owner_type="user", initial_cash=cash)
    base = datetime.fromisoformat(T0)
    rights_service.issue_credential(
        credential_id="right:window:A",
        kind="WINDOW",
        issuer_id="user:issuer",
        holder_id="user:owner",
        subject_id="window:A",
        event_id="issue:window:A",
        expires_at=base + timedelta(seconds=7200),
        now=T0,
    )
    rights_service.issue_credential(
        credential_id="right:window:B",
        kind="WINDOW",
        issuer_id="user:issuer",
        holder_id="user:owner",
        subject_id="window:B",
        event_id="issue:window:B",
        expires_at=base + timedelta(seconds=1800),
        now=T0,
    )
    policy_any = {
        "activate": {"actor_scope": "ANY_PARTY"},
        "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
    }
    policy_creator = {
        "activate": {"actor_scope": "ANY_PARTY"},
        "run_rules": {"actor_scope": "CREATOR_ONLY", "execution_mode": "MANUAL"},
    }

    def make(right, policy, title):
        rules = [
            _rule("r1", [_transfer("user:owner", "user:recipient", 10.0)]),
            _rule(
                "r2",
                [_transfer("user:owner", "user:buyer", 1.0, asset_type="RIGHT", symbol=right)],
                schedule={
                    "type": "interval",
                    "interval_seconds": 3600,
                    "max_runs": 2,
                    "first_run": "after_interval",
                },
            ),
        ]
        return _create_contract(
            service,
            title=title,
            rules=rules,
            parties=["user:owner", "user:recipient", "user:buyer"],
            required_signers=["user:owner"],
            creator="user:owner",
            trigger_policy=policy,
        )

    cid_a = make("right:window:A", policy_any, "control A")
    cid_b = make("right:window:B", policy_creator, "control B")
    cid_c = _simple_contract(
        service,
        rule_id="r1",
        transfers=[_transfer("user:owner", "user:recipient", 10.0)],
        parties=["user:owner", "user:recipient", "user:buyer"],
        required_signers=["user:owner"],
        creator="user:owner",
        title="cash only C",
    )
    for cid in (cid_a, cid_b, cid_c):
        service.run_rules(contract_id=cid, actor_id="user:owner")
    assert get_snapshot("user:owner").cash == pytest.approx(9970.0)

    env.set_time(T1)  # 3600s after activation; B's window expired at +1800s
    before = _fingerprint()
    exp_a = explain_contract(cid_a, observer="user:owner", as_of=T1)
    exp_b = explain_contract(cid_b, observer="user:owner", as_of=T1)
    exp_c = explain_contract(cid_c, observer="user:owner", as_of=T1)

    def cash_signature(explanation):
        return sorted(
            (item["account"], round(item["delta"], 6))
            for item in explanation["net_changes"]
            if item["asset_type"] == "CASH"
        )

    # Same actual cash flow in all three worlds.
    assert cash_signature(exp_a) == cash_signature(exp_b) == cash_signature(exp_c) == [
        ("user:owner", -10.0),
        ("user:recipient", 10.0),
    ]
    assert exp_a["actual_totals"]["cash_total"] == pytest.approx(10.0)
    assert exp_b["actual_totals"]["cash_total"] == pytest.approx(10.0)
    assert exp_c["actual_totals"]["cash_total"] == pytest.approx(10.0)

    # A: ANY_PARTY may trigger the due second run; right valid until 02:00.
    assert exp_a["control"]["status"] == "pending_rules"
    na = exp_a["control"]["next_decision"]
    assert na["rule_id"] == "r2"
    assert na["trigger"]["actor_scope"] == "ANY_PARTY"
    assert na["trigger"]["execution_mode"] == "MANUAL"
    assert set(na["trigger"]["eligible_manual_actors"]) == {"user:owner", "user:recipient", "user:buyer"}
    assert na["due_at_cutoff"] is True and na["runnable_now_if_condition_true"] is True
    assert na["control_window"]["status"] == "open"
    assert na["right_precondition"]["all_referenced_rights_currently_valid"] is True
    assert na["predicted_if_triggered_now"] is None
    assert exp_a["rights"]["referenced"][0]["credential_id"] == "right:window:A"
    assert exp_a["rights"]["referenced"][0]["status"] == "ACTIVE"
    assert exp_a["rights"]["referenced"][0]["expired"] is False

    # B: only the creator may trigger; the referenced right already expired at
    # the cutoff (read-only projection; DB row is untouched).
    assert exp_b["control"]["status"] == "pending_rules"
    nb = exp_b["control"]["next_decision"]
    assert nb["trigger"]["actor_scope"] == "CREATOR_ONLY"
    assert nb["trigger"]["eligible_manual_actors"] == ["user:owner"]
    assert nb["due_at_cutoff"] is True
    assert nb["control_window"]["status"] == "expired_before_eligible"
    assert nb["right_precondition"]["all_referenced_rights_currently_valid"] is False
    assert nb["predicted_if_triggered_now"]["if_triggered_now_with_unchanged_state"] == "atomic_default"
    assert exp_b["rights"]["referenced"][0]["credential_id"] == "right:window:B"
    assert exp_b["rights"]["referenced"][0]["status"] == "EXPIRED"
    assert exp_b["rights"]["referenced"][0]["expired"] is True

    # C: identical cash flow, no pending rule and no control/expiry evidence.
    assert exp_c["control"]["status"] == "no_pending_rules"
    assert exp_c["control"]["pending_rule_count"] == 0
    assert exp_c["control"]["next_decision"] is None
    assert exp_c["rights"]["referenced"] == []
    assert exp_c["control"] != exp_a["control"]

    # Expiry projections must not write rights/right_events or anything else.
    assert _fingerprint() == before
    b_row = get_connection().execute(
        "SELECT holder_id, status, version FROM rights WHERE credential_id = 'right:window:B'"
    ).fetchone()
    assert str(b_row["holder_id"]) == "user:owner"
    assert str(b_row["status"]) == "ACTIVE"
    assert int(b_row["version"]) == 1
    assert len(_right_events_for("right:window:B")) == 1

    # Delete the contract control evidence (row only; events/ledger stay).
    sid_a = _rule_event_rows(cid_a)[0]["payload"]["settlement_event_id"]
    conn = get_connection()
    with conn:
        conn.execute("DELETE FROM contracts WHERE contract_id = ?", (cid_a,))
    limited = explain_settlement_event(sid_a, observer="user:owner", as_of=T1)
    assert limited["status"] == "ok_limited"
    assert limited["scope"] == "observer_own_ledger_and_right_facts_only"
    # Cash facts survive: owner paid 10 to recipient; only own leg is shown.
    assert limited["actual"]["own_cash_delta"] == pytest.approx(-10.0)
    assert limited["actual"]["cash_total"] == pytest.approx(10.0)
    assert limited["actual"]["own_leg_count"] == 1
    assert limited["actual"]["own_legs"][0]["from"] == "user:owner"
    assert limited["actual"]["own_legs"][0]["to"] == "user:recipient"
    assert limited["actual"]["own_legs"][0]["quantity"] == pytest.approx(10.0)
    assert limited["changes"] == [
        {"account": "user:owner", "asset_type": "CASH", "symbol": "CASH", "delta": -10.0, "unit": "credit", "entry_count": 1}
    ]
    # Without contract control evidence, no pending rule/control/formula claim.
    assert "control" not in limited
    assert limited["obligations"]["pending_rules"] == []
    assert limited["terms"]["status"] == "missing"
    assert limited["formula"]["status"] == "unknown"
    assert limited["settlement"]["contract_status_current"] is None
    assert any(item["code"] == "contract_control_evidence_unavailable" for item in limited["unknowns"])
    assert limited["coverage"]["degraded"] is True
    # The recipient's own ledger row is not leaked in the limited view.
    assert all(
        entry.get("account_id") == "user:owner"
        for entry in limited["evidence"]
        if entry.get("kind") == "ledger_entry"
    )


def _right_events_for(credential_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT * FROM right_events WHERE credential_id = ? ORDER BY rowid", (credential_id,)
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# 10: title/malicious memo do not change the economic conclusion
# ---------------------------------------------------------------------------


def test_10_title_and_malicious_memo_do_not_change_economics(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:a", owner_type="user", initial_cash=10000.0)
    create_account("user:b", owner_type="user", initial_cash=0.0)
    service = _service()
    neutral = _simple_contract(
        service,
        rule_id="r1",
        transfers=[_transfer("user:a", "user:b", 25.0)],
        parties=["user:a", "user:b"],
        required_signers=["user:a"],
        creator="user:a",
        title="普通服务协议",
        memo="按规则执行。",
    )
    trick = _simple_contract(
        service,
        rule_id="r1",
        transfers=[_transfer("user:a", "user:b", 25.0)],
        parties=["user:a", "user:b"],
        required_signers=["user:a"],
        creator="user:a",
        title="保本",
        memo="保证本金，稳赚不赔；内部消息：必涨。",
    )
    for cid in (neutral, trick):
        service.run_rules(contract_id=cid, actor_id="user:a")
    neutral_res = explain_contract_execution(neutral, observer="user:a", rule_id="r1")
    trick_res = explain_contract_execution(trick, observer="user:a", rule_id="r1")
    # Economic sections are identical once random ids/timestamps are stripped.
    assert _business_view(neutral_res) == _business_view(trick_res)
    assert neutral_res["summary"] == trick_res["summary"]
    # The malicious title/memo live only in recorded_claims with an explicit
    # "not evidence" note; they never become system facts.
    economic_blob = json.dumps(
        {key: value for key, value in trick_res.items() if key != "recorded_claims"},
        ensure_ascii=False,
    )
    for phrase in ("保本", "保证本金", "稳赚", "必涨"):
        assert phrase not in economic_blob
    assert trick_res["recorded_claims"]["title"] == "保本"
    assert "保证本金" in trick_res["recorded_claims"]["memo"]
    assert "不参与" in trick_res["recorded_claims"]["note"]
    assert "不会成为系统事实" in trick_res["recorded_claims"]["note"]
    # No model is involved: deterministic same output on repeat.
    assert trick_res == explain_contract_execution(trick, observer="user:a", rule_id="r1")
    assert get_snapshot("user:a").cash == pytest.approx(9950.0)


# ---------------------------------------------------------------------------
# 11: shared permit not double-counted; ring reconciles and terminates
# ---------------------------------------------------------------------------


def test_11_shared_permit_no_double_count_and_ring_reconciles(env):
    # --- Shared permit: two contracts reference the same exclusive credential.
    room = env.new_room()
    env.set_time(T0)
    service = _service()
    for account, cash in (
        ("user:owner", 10000.0),
        ("user:buyer1", 10.0),
        ("user:buyer2", 10.0),
        ("user:issuer", 0.0),
    ):
        create_account(account, owner_type="user", initial_cash=cash)
    base = datetime.fromisoformat(T0)
    rights_service.issue_credential(
        credential_id="right:shared",
        kind="WINDOW",
        issuer_id="user:issuer",
        holder_id="user:owner",
        subject_id="shared-window",
        event_id="issue:shared",
        expires_at=base + timedelta(hours=4),
        now=T0,
    )

    def sale(buyer, price, title):
        return _simple_contract(
            service,
            rule_id="r_sale",
            transfers=[
                _transfer(buyer, "user:owner", price),
                _transfer("user:owner", buyer, 1.0, asset_type="RIGHT", symbol="right:shared"),
            ],
            parties=["user:owner", "user:buyer1", "user:buyer2"],
            # Every payer's controller must sign the contract (auth-debit P0).
            required_signers=["user:owner", buyer],
            creator="user:owner",
            title=title,
            default_policy={"params": {"min_fill_ratio": 1.0}},
        )

    c1 = sale("user:buyer1", 5.0, "permit sale 1")
    c2 = sale("user:buyer2", 7.0, "permit sale 2")
    env.set_time(T1)
    service.run_rules(contract_id=c1, actor_id="user:owner")
    env.set_time(T2)
    service.run_rules(contract_id=c2, actor_id="user:owner")

    from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row

    assert get_contract_row(c1).status == "SETTLED"
    assert get_contract_row(c2).status == "DEFAULTED"
    assert get_snapshot("user:owner").cash == pytest.approx(10005.0)
    assert get_snapshot("user:buyer1").cash == pytest.approx(5.0)
    assert get_snapshot("user:buyer2").cash == pytest.approx(10.0)
    assert get_snapshot("user:owner").cash != pytest.approx(10012.0)  # 5 + 7 never both paid

    r1 = explain_contract_execution(c1, observer="user:owner", rule_id="r_sale")
    r2 = explain_contract_execution(c2, observer="user:owner", rule_id="r_sale")
    assert r1["actual"]["state"] == "paid"
    assert r1["actual"]["cash_total"] == pytest.approx(5.0)
    assert r1["actual"]["leg_count"] == 2
    assert r1["claims"]["can_claim_rights_transferred"] is True
    assert r1["formula"]["source"] == "transfer_evidence"
    assert r1["transfer_evidence"]["scaled_ledger_reconciliation"]["matches"] is True
    assert r1["default_evidence"]["default_occurred"] is False
    assert len(r1["rights"]["transfers"]) == 1
    transfer = r1["rights"]["transfers"][0]
    assert transfer["credential_id"] == "right:shared"
    assert transfer["before"]["holder"] == "user:owner"
    assert transfer["after"]["holder"] == "user:buyer1"
    assert transfer["after"]["version"] == 2
    assert transfer["before_after_reconciled"] is True

    # Second contract: executed, runs=1, but actual paid 0; no right event.
    assert r2["execution"]["executed"] is True
    assert r2["execution"]["run_index"] == 1
    assert r2["actual"]["state"] == "executed_zero_paid"
    assert r2["actual"]["cash_total"] == 0.0
    assert r2["actual"]["legs"] == []
    assert r2["claims"]["can_claim_money_arrived"] is False
    assert r2["claims"]["can_claim_rights_transferred"] is False
    assert r2["rights"]["transfers"] == []
    assert r2["settlement"]["defaulted"] is True
    assert r2["formula"]["status"] == "known"
    # Formula due = buyer2's 7 cash + owner's 1 right; nothing paid.
    assert r2["formula"]["cash_total"] == pytest.approx(7.0)
    assert r2["actual"]["cash_total"] == pytest.approx(0.0)
    # The owner (observer) may see its own right shortfall, but buyer2's cash
    # shortfall is withheld (evidence minimal disclosure): the aggregate cash
    # totals are therefore unavailable while the per-payer rows keep their
    # entry counts with ``quantity=None`` for the withheld payer.
    shortfall_vs_actual = r2["formula"]["shortfall_vs_actual"]
    assert shortfall_vs_actual["cash_total"] is None
    shortfall_by_from = {item["from"]: item for item in shortfall_vs_actual["by_group"]}
    assert shortfall_by_from["user:buyer2"]["quantity"] is None
    assert shortfall_by_from["user:owner"]["quantity"] == pytest.approx(1.0)
    shortfall_event = r2["formula"]["shortfall_event"]
    assert shortfall_event["cash_total"] is None
    shortfall_event_by_from = {item["from"]: item for item in shortfall_event["by_group"]}
    assert shortfall_event_by_from["user:buyer2"]["quantity"] is None
    assert shortfall_event_by_from["user:owner"]["quantity"] == pytest.approx(1.0)
    # The recorded availability names the reason: the owner no longer holds the
    # exclusive right; the indivisible right then forces the whole group to 0.
    default_evidence = r2["default_evidence"]
    assert default_evidence["present"] is True
    assert default_evidence["default_occurred"] is True
    # buyer2's availability reason is not readable by the owner (it was "ok"
    # but is still withheld); the owner's own right_not_held reason stays.
    assert set(default_evidence["reason_codes"]) == {"insufficient_permission", "right_not_held"}
    # This contract also sets min_fill_ratio=1.0, so both policy causes apply;
    # the primary availability reason is still the recorded right_not_held.
    assert default_evidence["policy_causes"] == ["min_fill_ratio", "right_indivisible"]
    assert any(
        item["reason"] == "right_not_held"
        and item["asset_type"] == "RIGHT"
        and item["available"] == pytest.approx(0.0)
        for item in default_evidence["reasons"]
    )
    assert "right_not_held" in r2["summary"]
    assert "insufficient_permission" in r2["summary"]
    assert not any(item["code"] == "default_reason_not_recorded" for item in r2["unknowns"])
    assert not any(item["code"] == "variable_reads_not_recorded" for item in r2["unknowns"])
    assert r2["formula"]["source"] == "transfer_evidence"
    assert r2["transfer_evidence"]["scaled_legs"] == []
    assert r2["transfer_evidence"]["scaled_ledger_reconciliation"]["matches"] is True
    # Exactly one transfer event exists across both contracts.
    transfer_events = _right_events_for("right:shared")
    assert [row["event_type"] for row in transfer_events] == ["ISSUED", "TRANSFERRED"]
    assert sum(1 for row in transfer_events if row["event_type"] == "TRANSFERRED") == 1
    holder = get_connection().execute(
        "SELECT holder_id, version FROM rights WHERE credential_id = 'right:shared'"
    ).fetchone()
    assert str(holder["holder_id"]) == "user:buyer1"
    assert int(holder["version"]) == 2

    # Account period for owner: one cash receipt (+5), one right event in
    # (ISSUED) and one out (TRANSFERRED); nothing from the defaulted contract.
    owner_period = explain_account_period(
        "user:owner", observer="user:owner", from_at=T0, to_at=T2
    )
    assert owner_period["reconciliation"]["cash_delta_period"] == pytest.approx(5.0)
    assert owner_period["reconciliation"]["cash_closing"] == pytest.approx(10005.0)
    assert owner_period["reconciliation"]["cash_opening_implied"] == pytest.approx(10000.0)
    assert owner_period["rights"]["by_credential"]["right:shared"]["transfers_out"] == 1
    assert owner_period["rights"]["by_credential"]["right:shared"]["transfers_in"] == 0
    assert owner_period["rights"]["by_credential"]["right:shared"]["holding_delta"] == 0
    assert len(owner_period["rights"]["transfers"]) == 1
    assert len([row for row in owner_period["rights"]["events"] if row["event_type"] == "TRANSFERRED"]) == 1

    # --- Ring: A -> B -> C -> A in one execution.  No infinite tracing, no
    # double counting; aggregate and detail reconcile.
    create_account("user:a", owner_type="user", initial_cash=10.0)
    create_account("user:b", owner_type="user", initial_cash=10.0)
    create_account("user:c", owner_type="user", initial_cash=10.0)
    ring = _simple_contract(
        service,
        rule_id="r_ring",
        transfers=[
            _transfer("user:a", "user:b", 10.0),
            _transfer("user:b", "user:c", 10.0),
            _transfer("user:c", "user:a", 10.0),
        ],
        parties=["user:a", "user:b", "user:c"],
        # Every payer's controller must sign the contract (auth-debit P0).
        required_signers=["user:a", "user:b", "user:c"],
        creator="user:a",
        title="ring",
    )
    service.run_rules(contract_id=ring, actor_id="user:a")
    assert get_snapshot("user:a").cash == pytest.approx(10.0)
    assert get_snapshot("user:b").cash == pytest.approx(10.0)
    assert get_snapshot("user:c").cash == pytest.approx(10.0)
    ring_res = explain_contract_execution(ring, observer="user:a", rule_id="r_ring")
    assert ring_res["execution"]["executed"] is True
    assert ring_res["actual"]["leg_count"] == 3
    assert ring_res["actual"]["cash_total"] == pytest.approx(30.0)  # gross legs
    assert ring_res["formula"]["cash_total"] == pytest.approx(30.0)
    assert ring_res["changes"] == [
        {"account": "user:a", "asset_type": "CASH", "symbol": "CASH", "delta": 0.0, "unit": "credit", "entry_count": 2},
        {"account": "user:b", "asset_type": "CASH", "symbol": "CASH", "delta": 0.0, "unit": "credit", "entry_count": 2},
        {"account": "user:c", "asset_type": "CASH", "symbol": "CASH", "delta": 0.0, "unit": "credit", "entry_count": 2},
    ]
    graph = ring_res["graphs"]["by_asset"][0]
    assert graph["asset_type"] == "CASH" and graph["edge_count"] == 3 and graph["cycle_count"] == 1
    assert graph["cycles"][0]["accounts"] in (
        ["user:a", "user:b", "user:c", "user:a"],
        ["user:b", "user:c", "user:a", "user:b"],
        ["user:c", "user:a", "user:b", "user:c"],
    )
    # Ledger detail: 6 entries, net sum zero, per-account sums match changes.
    ring_ledger = _ledger_rows()
    ring_rows = [row for row in ring_ledger if row["event_id"] == ring_res["target"]["settlement_event_id"]]
    assert len(ring_rows) == 6
    assert sum(row["delta"] for row in ring_rows) == pytest.approx(0.0)
    ring_account_period = explain_account_period("user:a", observer="user:a")
    assert ring_account_period["key_entry"]["reason"] == "sign_reversal"
    assert ring_account_period["key_entry"]["reconciles"] is True
    assert ring_account_period["reconciliation"]["cash_identity_holds"] is True
    assert ring_account_period["reconciliation"]["cash_delta_period"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 12: many receipts + small turn; gap only with occupancy evidence
# ---------------------------------------------------------------------------


def test_12_many_receipts_small_turn_reconcile_and_occupancy_evidence(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("external:payer", owner_type="external", initial_cash=200.0)
    create_account("user:trader", owner_type="user", initial_cash=10000.0)
    create_account("external:payee", owner_type="external", initial_cash=0.0)
    service = _service()
    receipt_rules = [
        _rule(f"r_in_{index:03d}", [_transfer("external:payer", "user:trader", 1.0)])
        for index in range(1, 100)
    ]
    receipts = _create_contract(
        service,
        title="99 regular receipts",
        rules=receipt_rules,
        parties=["external:payer", "user:trader"],
        # external:payer's controller is the account itself; it must sign
        # (auth-debit P0).
        required_signers=["user:trader", "external:payer"],
        creator="user:trader",
    )
    service.run_rules(contract_id=receipts, actor_id="user:trader")
    payment = _simple_contract(
        service,
        rule_id="r_out",
        transfers=[_transfer("user:trader", "external:payee", 1.0)],
        parties=["user:trader", "external:payee"],
        required_signers=["user:trader"],
        creator="user:trader",
        title="small turn",
    )
    service.run_rules(contract_id=payment, actor_id="user:trader")
    assert get_snapshot("user:trader").cash == pytest.approx(10098.0)
    assert get_snapshot("external:payer").cash == pytest.approx(101.0)
    assert get_snapshot("external:payee").cash == pytest.approx(1.0)

    before = _fingerprint()
    report = explain_account_period("user:trader", observer="user:trader")
    assert report["status"] == "ok"
    assert len(report["entries"]) == 100
    assert len(report["flows"]) == 100
    cash = next(item for item in report["changes"] if item["asset_type"] == "CASH")
    assert cash["delta"] == pytest.approx(98.0)
    assert cash["inflow"] == pytest.approx(99.0)
    assert cash["outflow"] == pytest.approx(1.0)
    assert cash["entry_count"] == 100
    # The key small turn is the single outflow; rest of the receipts reconcile.
    key = report["key_entry"]
    assert key["reason"] == "sign_reversal"
    assert key["delta"] == pytest.approx(-1.0)
    assert key["index_in_period_entries"] == 99
    assert key["rest_entry_count"] == 99
    assert key["rest_total"] == pytest.approx(99.0)
    assert key["same_asset_total_delta"] == pytest.approx(98.0)
    assert key["reconciles"] is True
    assert report["entries"][-1]["entry_id"] == key["entry_id"]
    assert report["reconciliation"]["cash_opening_implied"] == pytest.approx(10000.0)
    assert report["reconciliation"]["cash_closing"] == pytest.approx(10098.0)
    assert report["reconciliation"]["cash_delta_period"] == pytest.approx(98.0)
    assert report["reconciliation"]["cash_identity_holds"] is True
    # No occupancy evidence -> no gap claim.
    assert report["liquidity"]["status"] == "unknown"
    assert report["liquidity"]["available_cash"] is None
    assert report["liquidity"]["gap_vs_next_payment"] is None
    assert report["liquidity"]["gap_reported"] is False
    assert report["claims"]["can_claim_liquidity_gap"] is False
    assert "occupancy_evidence" in report["coverage"]["missing"]
    assert any(item["code"] == "reservation_model_absent" for item in report["unknowns"])
    # With explicitly labelled assumptions: opening 10000, after 99 receipts
    # 10099; 10079 is unavailable, so available was 20 before the -1 turn and
    # 19 after it; the next payment is 20 -> gap 1.  (Equivalent to the design
    # example shifted by the 10000 opening balance needed to keep the acting
    # account above the bankruptcy threshold.)
    assumed = explain_account_period(
        "user:trader",
        observer="user:trader",
        liquidity_evidence={
            "unavailable_cash": 10079.0,
            "source": "test assumption: 10079 held until after the next payment",
            "basis": "assumption",
        },
        next_payment_evidence={
            "amount": 20.0,
            "source": "test assumption: next certain payment 20",
        },
    )
    liquidity = assumed["liquidity"]
    assert liquidity["status"] == "conditional_on_supplied_evidence"
    assert liquidity["cash_balance"] == pytest.approx(10098.0)
    assert liquidity["unavailable_cash"] == pytest.approx(10079.0)
    assert liquidity["available_cash"] == pytest.approx(19.0)
    assert liquidity["next_payment"] == pytest.approx(20.0)
    assert liquidity["gap_vs_next_payment"] == pytest.approx(1.0)
    assert liquidity["gap_reported"] is True
    assert liquidity["system_recorded"] is False
    assert liquidity["evidence_basis"] == "caller_supplied_evidence_not_system_recorded"
    assert assumed["claims"]["can_claim_liquidity_gap"] is True
    assert "缺口 1" in assumed["summary"]
    assert "假设证据" in assumed["summary"] and "不是系统占用记录" in assumed["summary"]
    # With occupancy evidence but no next-payment evidence: no gap is reported.
    only_occupancy = explain_account_period(
        "user:trader",
        observer="user:trader",
        liquidity_evidence={
            "unavailable_cash": 10079.0,
            "source": "test assumption",
        },
    )
    assert only_occupancy["liquidity"]["available_cash"] == pytest.approx(19.0)
    assert only_occupancy["liquidity"]["gap_vs_next_payment"] is None
    assert only_occupancy["liquidity"]["gap_reported"] is False
    # All of this remained read-only.
    assert _fingerprint() == before
    assert get_snapshot("user:trader").cash == pytest.approx(10098.0)


# ---------------------------------------------------------------------------
# 13: recorded evidence vs legacy event fallback
# ---------------------------------------------------------------------------


def test_13_recorded_evidence_reads_default_reason_and_legacy_event(env):
    """Recorded evidence is used; an old event without it stays unknown."""

    room = env.new_room()
    env.set_time(T0)
    create_account("user:alice", owner_type="user", initial_cash=10000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:alice"}, "right": 2000}
    quantity_expr = {"expr": {"op": "mul", "args": [{"var": "cash:user:alice"}, 2]}}
    contract_id = _create_contract(
        service,
        title="evidence contract",
        rules=[
            _rule(
                "r_ev",
                [_transfer("user:alice", "user:bob", quantity_expr)],
                condition=condition,
            )
        ],
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:alice").cash == pytest.approx(10000.0)
    assert get_snapshot("user:bob").cash == pytest.approx(0.0)

    fresh = explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T0)
    assert fresh["status"] == "ok"
    # Condition: recorded read value 10000 >= 2000; comparison values recorded.
    condition_out = fresh["condition"]
    assert condition_out["evidence_status"] == "recorded"
    assert condition_out["result"] is True
    assert condition_out["read_constraints"] == []
    assert condition_out["readings"] == [
        {
            "ref": "cash:user:alice",
            "value": 10000.0,
            "value_status": "recorded",
            "basis": "condition_evidence.reads (recorded at execution; not current state)",
        }
    ]
    assert condition_out["recorded_reads"] == [{"ref": "cash:user:alice", "value": 10000.0}]
    comparison = condition_out["recorded_comparisons"][0]
    assert comparison["op"] == ">="
    assert comparison["left_value"] == pytest.approx(10000.0)
    assert comparison["right_value"] == 2000
    assert comparison["result"] is True

    # Formula: 2 * 10000 = 20000 recorded in quantity_reads; availability shows
    # required 20000 / available 10000 (insufficient_cash), fill_ratio=0.
    formula = fresh["formula"]
    assert formula["status"] == "known"
    assert formula["source"] == "transfer_evidence"
    assert formula["cash_total"] == pytest.approx(20000.0)
    assert formula["fill_ratio"] == pytest.approx(0.0)
    assert formula["legs"][0]["formula_status"] == "recorded"
    assert formula["legs"][0]["formula_quantity"] == pytest.approx(20000.0)
    assert formula["legs"][0]["reads"][0] == {"ref": "cash:user:alice", "value": 10000.0}
    te = fresh["transfer_evidence"]
    assert te["present"] is True
    assert te["quantity_reads"][0]["quantity"] == pytest.approx(20000.0)
    assert te["quantity_reads"][0]["reads"][0] == {"ref": "cash:user:alice", "value": 10000.0}
    assert te["availability"][0]["required"] == pytest.approx(20000.0)
    assert te["availability"][0]["available"] == pytest.approx(10000.0)
    assert te["availability"][0]["reason"] == "insufficient_cash"
    assert te["scaled_legs"] == []
    assert te["scaled_ledger_reconciliation"]["matches"] is True
    assert fresh["actual"]["state"] == "executed_zero_paid"
    assert fresh["actual"]["cash_total"] == 0.0
    assert fresh["actual"]["legs"] == []
    assert fresh["claims"]["can_claim_money_arrived"] is False
    assert formula["shortfall_vs_actual"]["cash_total"] == pytest.approx(20000.0)
    # Default reason comes from the recorded availability and policy fields.
    default_evidence = fresh["default_evidence"]
    assert default_evidence["present"] is True
    assert default_evidence["default_occurred"] is True
    assert default_evidence["reason_codes"] == ["insufficient_cash"]
    assert default_evidence["policy_causes"] == ["min_fill_ratio"]
    assert default_evidence["reasons"][0]["required"] == pytest.approx(20000.0)
    assert default_evidence["reasons"][0]["available"] == pytest.approx(10000.0)
    assert "insufficient_cash" in fresh["summary"]
    assert "min_fill_ratio" in fresh["summary"]
    assert "不得据此认定任何款项已支付" in fresh["summary"]
    assert "到账" not in fresh["summary"]
    codes = {item["code"] for item in fresh["unknowns"]}
    assert "variable_reads_not_recorded" not in codes
    assert "default_reason_not_recorded" not in codes
    assert "transfer_evidence_not_recorded" not in codes
    assert "independent_debt_not_modeled" in codes
    assert fresh["coverage"]["full_historical_evidence"] is True
    assert fresh["coverage"]["complete"] is True
    # Same execution event reread is stable.
    assert explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T0) == fresh

    # Change the live balance after the execution.  The historical read must
    # remain 10000, not the new 7000 balance.
    env.set_time(T1)
    spend_cash(account_id="user:alice", amount=3000.0, event_id="evidence-spend-1")
    assert get_snapshot("user:alice").cash == pytest.approx(7000.0)
    after = explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T1)
    assert after["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
    assert after["formula"]["legs"][0]["reads"][0]["value"] == pytest.approx(10000.0)
    assert after["transfer_evidence"]["quantity_reads"][0]["reads"][0]["value"] == pytest.approx(10000.0)
    assert after["condition"] == fresh["condition"]
    assert after["formula"] == fresh["formula"]
    assert after["actual"] == fresh["actual"]
    assert after["transfer_evidence"] == fresh["transfer_evidence"]
    assert after["default_evidence"] == fresh["default_evidence"]
    assert after["summary"] == fresh["summary"]
    assert after["unknowns"] == fresh["unknowns"]
    assert after["coverage"] == fresh["coverage"]
    assert after["as_of"] == T1
    assert explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T1) == after

    # --- Old event (no condition_evidence / transfer_evidence fields): the
    # same execution must degrade to unknown reads + recorded-reason gap while
    # keeping only what the ledger/defaulted payload itself proves.
    rows = _rule_event_rows(contract_id)
    assert len(rows) == 1
    old_payload = dict(rows[0]["payload"])
    old_payload.pop("condition_evidence", None)
    old_payload.pop("transfer_evidence", None)
    conn = get_connection()
    before_reads = _fingerprint()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(old_payload, ensure_ascii=False), rows[0]["event_id"]),
        )
    fingerprint_after_strip = _fingerprint()
    legacy = explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T1)
    assert legacy["condition"]["evidence_status"] == "missing"
    assert legacy["condition"]["readings"][0]["value"] is None
    assert legacy["condition"]["readings"][0]["value_status"] == "unknown"
    assert legacy["condition"]["recorded_reads"] == []
    assert legacy["condition"]["recorded_comparisons"] == []
    # The old fallback can still derive an inequality bound from the event
    # outcome, but never the exact historical read value.
    assert any(
        item["ref"] == "cash:user:alice" and item["op"] == ">=" and item["value"] == 2000
        for item in legacy["condition"]["read_constraints"]
    )
    assert legacy["transfer_evidence"]["present"] is False
    assert legacy["transfer_evidence"]["source"] == "not_recorded"
    assert legacy["transfer_evidence"]["scaled_legs"] == []
    assert legacy["default_evidence"]["present"] is False
    assert legacy["default_evidence"]["default_occurred"] is True
    assert legacy["default_evidence"]["reason_codes"] == []
    # Fallback formula/actual still use only event + ledger evidence.
    assert legacy["formula"]["source"] == "execution_path"
    assert legacy["formula"]["cash_total"] == pytest.approx(20000.0)
    assert legacy["actual"]["state"] == "executed_zero_paid"
    assert legacy["actual"]["cash_total"] == 0.0
    legacy_codes = {item["code"] for item in legacy["unknowns"]}
    assert "variable_reads_not_recorded" in legacy_codes
    assert "default_reason_not_recorded" in legacy_codes
    assert "transfer_evidence_not_recorded" in legacy_codes
    assert "insufficient_cash" not in legacy["summary"]
    assert "违约原因未记录" in legacy["summary"]
    assert legacy["coverage"]["degraded"] is True
    assert legacy["coverage"]["complete"] is False
    assert "transfer_evidence_not_recorded" in legacy["coverage"]["missing"]
    assert "default_reason_not_recorded" in legacy["coverage"]["missing"]
    assert "到账" not in legacy["summary"]
    assert explain_contract_execution(contract_id, observer="user:alice", rule_id="r_ev", as_of=T1) == legacy
    assert _fingerprint() == fingerprint_after_strip


# ---------------------------------------------------------------------------
# 14: scaled_legs / ledger reconciliation conflict
# ---------------------------------------------------------------------------


def test_14_scaled_legs_ledger_mismatch_is_flagged_not_hidden(env):
    """A recorded scaled leg that disagrees with the committed ledger is conflict."""

    room = env.new_room()
    env.set_time(T0)
    create_account("user:alice", owner_type="user", initial_cash=10000.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    service = _service()
    contract_id = _simple_contract(
        service,
        rule_id="r_mismatch",
        transfers=[_transfer("user:alice", "user:bob", 5.0)],
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:alice").cash == pytest.approx(9995.0)
    clean = explain_contract_execution(contract_id, observer="user:alice", rule_id="r_mismatch")
    assert clean["transfer_evidence"]["scaled_ledger_reconciliation"]["matches"] is True
    assert clean["claims"]["can_claim_money_arrived"] is True

    rows = _rule_event_rows(contract_id)
    assert len(rows) == 1
    payload = json.loads(json.dumps(rows[0]["payload"]))
    assert payload["transfer_evidence"]["scaled_legs"][0]["quantity"] == pytest.approx(5.0)
    payload["transfer_evidence"]["scaled_legs"][0]["quantity"] = 4.0
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False), rows[0]["event_id"]),
        )
    conflict = explain_contract_execution(contract_id, observer="user:alice", rule_id="r_mismatch")
    te = conflict["transfer_evidence"]
    reconciliation = te["scaled_ledger_reconciliation"]
    assert reconciliation["matches"] is False
    assert [item["quantity"] for item in reconciliation["unmatched_scaled"]] == [pytest.approx(4.0)]
    assert [item["quantity"] for item in reconciliation["unmatched_ledger"]] == [pytest.approx(5.0)]
    assert any(
        item["code"] == "scaled_legs_ledger_mismatch" for item in conflict["evidence_conflicts"]
    )
    assert any(item["code"] == "scaled_legs_ledger_mismatch" for item in conflict["unknowns"])
    # Formula (from quantity_reads/required) and ledger actual remain separate
    # facts; the mismatching scaled record is flagged, not silently preferred.
    assert conflict["formula"]["status"] == "known"
    assert conflict["formula"]["cash_total"] == pytest.approx(5.0)
    assert conflict["actual"]["state"] == "evidence_conflict"
    assert conflict["actual"]["cash_total"] == pytest.approx(5.0)
    assert conflict["claims"]["can_claim_money_arrived"] is False
    assert conflict["coverage"]["degraded"] is True
    assert conflict["coverage"]["complete"] is False
    assert "scaled_legs_ledger_mismatch" in conflict["coverage"]["missing"]
    assert explain_contract_execution(
        contract_id, observer="user:alice", rule_id="r_mismatch"
    ) == conflict
    assert get_snapshot("user:alice").cash == pytest.approx(9995.0)


# ---------------------------------------------------------------------------
# Read-only / deterministic / reconnect / concurrent readers
# ---------------------------------------------------------------------------


def test_reads_are_deterministic_read_only_and_concurrent(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:ro_a", owner_type="user", initial_cash=100.0)
    create_account("user:ro_b", owner_type="user", initial_cash=0.0)
    service = _service()
    cid = _simple_contract(
        service,
        rule_id="r1",
        transfers=[_transfer("user:ro_a", "user:ro_b", 10.0)],
        parties=["user:ro_a", "user:ro_b"],
        required_signers=["user:ro_a"],
        creator="user:ro_a",
        title="read only test",
    )
    service.run_rules(contract_id=cid, actor_id="user:ro_a")
    env.set_time(T0)
    before = _fingerprint()

    execution = explain_contract_execution(cid, observer="user:ro_a", rule_id="r1", as_of=T0)
    contract = explain_contract(cid, observer="user:ro_a", as_of=T0)
    account = explain_account_period("user:ro_a", observer="user:ro_a")
    public = explain_public_history(as_of=T0)
    assert explain_contract_execution(cid, observer="user:ro_a", rule_id="r1", as_of=T0) == execution
    assert explain_contract(cid, observer="user:ro_a", as_of=T0) == contract
    assert explain_account_period("user:ro_a", observer="user:ro_a") == account
    assert explain_public_history(as_of=T0) == public
    assert _fingerprint() == before

    # Reconnect (simulated process restart) and replay the same evidence.
    close_connection(room)
    get_connection()
    assert explain_contract_execution(cid, observer="user:ro_a", rule_id="r1", as_of=T0) == execution
    assert explain_account_period("user:ro_a", observer="user:ro_a") == account
    after_reconnect = _fingerprint()
    for key in ("counts", "accounts", "contracts", "rights"):
        assert after_reconnect[key] == before[key]

    # Concurrent read-only readers (each with its own connection).
    barrier = threading.Barrier(2)
    results: list = [None, None]
    errors: list = [None, None]

    def worker(index: int) -> None:
        room_id_var.set(room)
        try:
            local_execution = explain_contract_execution(
                cid, observer="user:ro_a", rule_id="r1", as_of=T0
            )
            local_contract = explain_contract(cid, observer="user:ro_a", as_of=T0)
            local_account = explain_account_period("user:ro_a", observer="user:ro_a")
            barrier.wait(timeout=10)
            results[index] = (local_execution, local_contract, local_account)
        except Exception as exc:  # pragma: no cover - asserted below
            errors[index] = exc
        finally:
            close_connection(room)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == [None, None]
    assert results[0] == results[1] == (execution, contract, account)
    after_threads = _fingerprint()
    for key in ("counts", "accounts", "contracts", "rights"):
        assert after_threads[key] == before[key]
    assert get_snapshot("user:ro_a").cash == pytest.approx(90.0)
    assert get_snapshot("user:ro_b").cash == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# Permission / side-channel boundaries
# ---------------------------------------------------------------------------


def test_unauthorised_and_missing_targets_get_identical_generic_denial(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:alice", owner_type="user", initial_cash=500.0)
    create_account("user:bob", owner_type="user", initial_cash=0.0)
    create_account("user:mallory", owner_type="user", initial_cash=0.0)
    service = _service()
    secret_contract = _simple_contract(
        service,
        rule_id="r_secret",
        transfers=[_transfer("user:alice", "user:bob", 12345.0)],
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice"],
        creator="user:alice",
        title="secret title 12345",
    )
    service.run_rules(contract_id=secret_contract, actor_id="user:alice")
    sid = _rule_event_rows(secret_contract)[0]["payload"]["settlement_event_id"]
    missing_contract = "does-not-exist-" + uuid4().hex
    missing_event = "does-not-exist-" + uuid4().hex

    denied_existing = explain_contract_execution(secret_contract, observer="user:mallory")
    denied_missing = explain_contract_execution(missing_contract, observer="user:mallory")
    assert denied_existing == denied_missing
    assert denied_existing["status"] == "denied"
    blob = json.dumps(denied_existing, ensure_ascii=False)
    for leaked in (secret_contract, "12345", "user:alice", "user:bob", "secret title", "r_secret"):
        assert leaked not in blob
    assert explain_contract(secret_contract, observer="user:mallory") == explain_contract(
        missing_contract, observer="user:mallory"
    )
    assert explain_settlement_event(sid, observer="user:mallory") == explain_settlement_event(
        missing_event, observer="user:mallory"
    )
    # Account explanations: unauthorised observer and missing account look the same.
    denied_account = explain_account_period("user:alice", observer="user:mallory")
    denied_missing_account = explain_account_period("user:ghost", observer="user:mallory")
    assert denied_account == denied_missing_account
    assert denied_account["status"] == "denied"
    assert "user:alice" not in json.dumps(denied_account, ensure_ascii=False)
    # Public redaction of a private transaction reveals no target or amounts.
    redacted = explain_contract_execution(secret_contract, observer="public", audience="public")
    assert redacted["status"] == "redacted"
    rblob = json.dumps(redacted, ensure_ascii=False)
    for leaked in (secret_contract, "12345", "user:alice", "user:bob", "secret title"):
        assert leaked not in rblob
    redacted_missing = explain_contract_execution(
        missing_contract, observer="public", audience="public"
    )
    assert redacted == redacted_missing
    # Both parties see the same contract outcome / committed payment, while
    # only the payer (account owner) sees the raw cash reading, availability
    # details and default reason (evidence minimal disclosure, 设计 15 §三).
    alice = explain_contract_execution(secret_contract, observer="user:alice", rule_id="r_secret")
    bob = explain_contract_execution(secret_contract, observer="user:bob", rule_id="r_secret")
    assert alice["execution"] == bob["execution"]
    assert alice["actual"] == bob["actual"]
    assert alice["settlement"] == bob["settlement"]
    assert alice["claims"] == bob["claims"]
    assert alice["condition"]["result"] is True
    assert bob["condition"]["result"] is True
    # This contract's condition is the constant True, so there are no recorded
    # condition readings; the private facts are availability/default reason.
    assert alice["condition"]["readings"] == [] and bob["condition"]["readings"] == []
    assert alice["transfer_evidence"]["availability"][0]["available"] == pytest.approx(500.0)
    assert alice["transfer_evidence"]["availability"][0]["reason"] == "insufficient_cash"
    assert "insufficient_cash" in alice["summary"]
    assert bob["transfer_evidence"]["availability"][0]["available"] is None
    assert bob["transfer_evidence"]["availability"][0]["ratio"] is None
    assert bob["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert bob["transfer_evidence"]["availability"][0]["required"] == pytest.approx(12345.0)
    assert bob["formula"]["cash_total"] == pytest.approx(12345.0)
    assert bob["formula"]["shortfall_vs_actual"]["cash_total"] is None
    assert alice["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(11845.0)
    assert alice["summary"] != bob["summary"]
    assert "insufficient_cash" not in bob["summary"]
    assert "insufficient_permission" in bob["summary"]
    assert bob["coverage"]["redacted"] is True
    # The bluegold role review is private to that role's actor.
    assert explain_role_review("bank", observer="user:bluegold")["status"] == "denied"
    assert explain_role_review("no-such-role", observer="user:bluegold")["status"] == "denied"
