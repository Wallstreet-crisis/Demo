"""P3 陌生经济结构、跨合约关系与决策比较 (设计14 §4-§5).

All cases use the real contract/ledger/rights engines and the read-only
``economic_explain`` service.  No model, no new primitive and no write from the
explanation path: explanatory calls are checked against a before/after DB
fingerprint.
"""

from __future__ import annotations

import json
import sys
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
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import (
    explain_account_period,
    explain_contract,
    explain_contract_execution,
)


T0 = "2026-12-16T09:00:00+00:00"
T1 = "2026-12-16T10:00:00+00:00"
T2 = "2026-12-16T12:00:00+00:00"
ALL_OR_NOTHING = {"params": {"min_fill_ratio": 1.0}}


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms = []

    def new_room(self) -> str:
        rid = f"rel-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        schema.init_schema()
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


def _rule(rule_id: str, transfers, *, condition=True, schedule=None):
    return {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": transfers},
    }


def _create_contract(
    service: ContractService,
    *,
    title: str,
    rules,
    parties,
    required_signers,
    creator: str,
    trigger_policy=None,
    activate: bool = True,
) -> str:
    cid = service.create_contract(
        kind="RULES",
        title=title,
        terms={"rules": rules},
        parties=list(parties),
        required_signers=list(required_signers),
        actor_id=creator,
        trigger_policy=trigger_policy,
    )
    for signer in required_signers:
        service.sign_contract(contract_id=cid, signer=signer)
    if activate:
        service.activate_contract(contract_id=cid, actor_id=creator)
    return cid


def _cash(account: str) -> float:
    return float(get_snapshot(account).cash)


def _fingerprint(room: str) -> dict:
    conn = get_connection()
    tables = (
        "accounts",
        "positions",
        "ledger_entries",
        "contracts",
        "events",
        "rights",
        "right_events",
        "game_meta",
    )
    out = {}
    for table in tables:
        out[table] = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
    out["cash"] = {
        row["account_id"]: round(float(row["cash"]), 6)
        for row in conn.execute("SELECT account_id, cash FROM accounts ORDER BY account_id")
    }
    out["contract_status"] = [
        (row["contract_id"], row["status"])
        for row in conn.execute("SELECT contract_id, status FROM contracts ORDER BY contract_id")
    ]
    return out


# ---------------------------------------------------------------------------
# 1. Paying a fee for a lock / non-transfer (design14 §5 example 1)
# ---------------------------------------------------------------------------


def test_fee_for_lock_is_explained_as_fee_plus_lock_not_unproved_purchase(env):
    room = env.new_room()
    env.set_time(T0)
    with env.use(room):
        create_account("user:buyer", owner_type="user", initial_cash=100000.0)
        create_account("user:holder", owner_type="user", initial_cash=0.0)
        create_account("user:third", owner_type="user", initial_cash=100000.0)
        create_account("user:issuer", owner_type="user", initial_cash=0.0)
        base = datetime.fromisoformat(T0)
        expiry = base + timedelta(hours=2)
        rights_service.issue_credential(
            credential_id="right:slot",
            kind="TRANSFERABLE_RIGHT",
            issuer_id="user:issuer",
            holder_id="user:holder",
            subject_id="slot:one",
            event_id="issue:slot",
            expires_at=expiry,
            now=T0,
        )
        service = _service()
        # Two separate facts: a fixed fee paid to the holder, and a lock on the
        # credential held by the buyer's side.  The contract does not read the
        # lock status, so the explanation may not claim enforcement was bought.
        fee_cid = _create_contract(
            service,
            title="四点前不转让的固定费用",
            rules=[_rule("r_fee", [_transfer("user:buyer", "user:holder", 20000.0)])],
            parties=["user:buyer", "user:holder"],
            required_signers=["user:buyer", "user:holder"],
            creator="user:buyer",
        )
        transfer_cid = _create_contract(
            service,
            title="第三方求购时段",
            rules=[
                _rule(
                    "r_try",
                    [
                        _transfer("user:third", "user:holder", 50000.0),
                        _transfer(
                            "user:holder",
                            "user:third",
                            1.0,
                            asset_type="RIGHT",
                            symbol="right:slot",
                        ),
                    ],
                )
            ],
            parties=["user:holder", "user:third"],
            required_signers=["user:holder", "user:third"],
            creator="user:third",
        )
        rights_service.lock_credential(
            credential_id="right:slot",
            holder_id="user:holder",
            locked_by="user:buyer",
            expected_version=1,
            event_id="lock:slot:1",
            lock_expires_at=expiry,
            now=T0,
        )
        service.run_rules(contract_id=fee_cid, actor_id="user:buyer")
        service.run_rules(contract_id=transfer_cid, actor_id="user:third")

        before = _fingerprint(room)
        fee_exp = explain_contract(fee_cid, observer="user:buyer")
        transfer_exp = explain_contract(transfer_cid, observer="user:holder")
        holder_period = explain_account_period(
            "user:holder", observer="user:holder", from_at=T0, to_at=T1
        )
        third_exp = explain_contract(transfer_cid, observer="user:third")
        after = _fingerprint(room)
        assert after == before

    # Fee is a real cash exchange; it transfers no right.
    assert fee_exp["actual_totals"]["cash_total"] == pytest.approx(20000.0)
    assert fee_exp["claims"]["can_claim_rights_transferred"] is False
    assert fee_exp["rights"]["transfers"] == []
    # The attempted third-party transfer is blocked by the lock: no cash, no right.
    assert after["cash"]["user:holder"] == pytest.approx(20000.0)
    assert transfer_exp["claims"]["can_claim_rights_transferred"] is False
    assert transfer_exp["actual_totals"]["cash_total"] == 0.0
    assert third_exp["actual_totals"]["cash_total"] == 0.0
    # The holder period shows the fee and the lock event, without inventing a
    # completed transfer or a product name.
    holder_rights = holder_period["rights"]
    assert holder_period["reconciliation"]["cash_delta_period"] == pytest.approx(20000.0)
    event_types = [row["event_type"] for row in holder_rights["events"]]
    assert "LOCKED" in event_types
    assert "TRANSFERRED" not in event_types
    assert holder_rights.get("by_credential", {}).get("right:slot", {}).get("transfers_out", 0) == 0
    blob = json.dumps({"fee": fee_exp, "period": holder_period}, ensure_ascii=False)
    for overclaim in ("买到了排他", "保证不转让"):
        assert overclaim not in blob


# ---------------------------------------------------------------------------
# 2. A party can block the project and earns from that block (design14 §5 ex.2)
# ---------------------------------------------------------------------------


def _blocking_world(env, *, release_first: bool):
    room = env.new_room()
    env.set_time(T0)
    with env.use(room):
        create_account("user:applicant", owner_type="user", initial_cash=100000.0)
        create_account("user:gatekeeper", owner_type="user", initial_cash=0.0)
        service = _service()
        gate_policy = {
            "activate": {"actor_scope": "ANY_PARTY"},
            "run_rules": {"actor_scope": "CREATOR_ONLY", "execution_mode": "MANUAL"},
        }
        side_policy = {
            "activate": {"actor_scope": "ANY_PARTY"},
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
        }
        gate_cid = _create_contract(
            service,
            title="放行决定",
            rules=[_rule("r_release", [_transfer("user:applicant", "user:gatekeeper", 50000.0)])],
            parties=["user:applicant", "user:gatekeeper"],
            required_signers=["user:applicant", "user:gatekeeper"],
            creator="user:gatekeeper",
            trigger_policy=gate_policy,
        )
        side_cid = _create_contract(
            service,
            title="未获放行时的固定给付",
            rules=[
                _rule(
                    "r_side",
                    [_transfer("user:applicant", "user:gatekeeper", 60000.0)],
                    condition={
                        "op": "==",
                        "left": {"var": f"contract.status:{gate_cid}"},
                        "right": "ACTIVE",
                    },
                )
            ],
            parties=["user:applicant", "user:gatekeeper"],
            required_signers=["user:applicant", "user:gatekeeper"],
            creator="user:applicant",
            trigger_policy=side_policy,
        )
        if release_first:
            service.run_rules(contract_id=gate_cid, actor_id="user:gatekeeper")
        service.run_rules(contract_id=side_cid, actor_id="user:applicant")
        conn = get_connection()
        side_event_rows = conn.execute(
            "SELECT event_id FROM events WHERE contract_id = ? "
            "AND lower(event_type) LIKE '%rule_executed%' ORDER BY rowid",
            (side_cid,),
        ).fetchall()
        side_event_ids = [str(row["event_id"]) for row in side_event_rows]
        gate_exp = explain_contract(gate_cid, observer="user:gatekeeper")
        side_exp = explain_contract(side_cid, observer="user:gatekeeper")
        period = explain_account_period(
            "user:gatekeeper", observer="user:gatekeeper", from_at=T0, to_at=T1
        )
        return {
            "room": room,
            "gate_cid": gate_cid,
            "side_cid": side_cid,
            "gate": gate_exp,
            "side": side_exp,
            "period": period,
            "side_event_ids": side_event_ids,
        }


def test_blocking_control_and_beneficiary_are_both_explained(env):
    blocked = _blocking_world(env, release_first=False)
    released = _blocking_world(env, release_first=True)

    with env.use(blocked["room"]):
        assert _cash("user:gatekeeper") == pytest.approx(60000.0)
        assert _cash("user:applicant") == pytest.approx(40000.0)
    with env.use(released["room"]):
        assert _cash("user:gatekeeper") == pytest.approx(50000.0)
        assert _cash("user:applicant") == pytest.approx(50000.0)

    # Control: only the gatekeeper can release; while blocked that control is
    # still open and the side payment actually executed.
    gate_next = blocked["gate"]["control"]["next_decision"]
    assert gate_next["rule_id"] == "r_release"
    assert gate_next["trigger"]["actor_scope"] == "CREATOR_ONLY"
    assert gate_next["trigger"]["eligible_manual_actors"] == ["user:gatekeeper"]
    assert blocked["side"]["actual_totals"]["cash_total"] == pytest.approx(60000.0)
    assert blocked["period"]["reconciliation"]["cash_delta_period"] == pytest.approx(60000.0)

    # Release: gate settles for 5 万; the side condition is false and pays 0.
    assert released["gate"]["actual_totals"]["cash_total"] == pytest.approx(50000.0)
    assert released["gate"]["control"]["status"] == "no_pending_rules"
    assert released["side"]["actual_totals"]["cash_total"] == pytest.approx(0.0)
    assert released["period"]["reconciliation"]["cash_delta_period"] == pytest.approx(50000.0)
    with env.use(released["room"]):
        side_event = explain_contract_execution(
            released["side_cid"],
            observer="user:gatekeeper",
            execution_event_id=released["side_event_ids"][0],
        )
    assert side_event["condition"]["result"] is False
    if side_event["condition"].get("readings"):
        reading = side_event["condition"]["readings"][0]
        assert reading["ref"].startswith("contract.status:")
        assert reading["value"] == "SETTLED"

    # Legal blocking plus a payout is described as facts, never as fraud/motive.
    summary_blob = "\n".join(
        [
            str(blocked["side"]["summary"]),
            str(released["side"]["summary"]),
            str(blocked["gate"]["summary"]),
            str(released["gate"]["summary"]),
        ]
    )
    for forbidden in ("诈骗", "恶意", "故意破坏", "诈骗者"):
        assert forbidden not in summary_blob
    # The two worlds differ in amount and in control evidence, while the same
    # contracts and terms produced the difference by one executable choice.
    assert blocked["period"]["reconciliation"]["cash_delta_period"] - released[
        "period"
    ]["reconciliation"]["cash_delta_period"] == pytest.approx(10000.0)


# ---------------------------------------------------------------------------
# 3. Same cash flow, different rights change (design14 §4-§5)
# ---------------------------------------------------------------------------


def test_same_cash_flow_with_and_without_right_transfer(env):
    room_cash = env.new_room()
    room_swap = env.new_room()
    results = {}
    for room, with_right in ((room_cash, False), (room_swap, True)):
        env.set_time(T0)
        with env.use(room):
            create_account("user:buyer", owner_type="user", initial_cash=100000.0)
            create_account("user:holder", owner_type="user", initial_cash=0.0)
            create_account("user:issuer", owner_type="user", initial_cash=0.0)
            if with_right:
                rights_service.issue_credential(
                    credential_id="right:slot",
                    kind="TRANSFERABLE_RIGHT",
                    issuer_id="user:issuer",
                    holder_id="user:holder",
                    subject_id="slot:one",
                    event_id="issue:slot",
                    expires_at=datetime.fromisoformat(T0) + timedelta(hours=2),
                    now=T0,
                )
            transfers = [_transfer("user:buyer", "user:holder", 5000.0)]
            if with_right:
                transfers.append(
                    _transfer(
                        "user:holder", "user:buyer", 1.0, asset_type="RIGHT", symbol="right:slot"
                    )
                )
            service = _service()
            cid = _create_contract(
                service,
                title="现金换取或交换",
                rules=[_rule("r1", transfers)],
                parties=["user:buyer", "user:holder"],
                required_signers=["user:buyer", "user:holder"],
                creator="user:buyer",
            )
            service.run_rules(contract_id=cid, actor_id="user:buyer")
            results[with_right] = {
                "contract": explain_contract(cid, observer="user:buyer"),
                "period": explain_account_period(
                    "user:buyer", observer="user:buyer", from_at=T0, to_at=T1
                ),
            }

    for with_right in (False, True):
        r = results[with_right]
        assert r["contract"]["actual_totals"]["cash_total"] == pytest.approx(5000.0)
        assert r["period"]["reconciliation"]["cash_delta_period"] == pytest.approx(-5000.0)
        assert r["period"]["reconciliation"]["cash_closing"] == pytest.approx(95000.0)
    # Same cash, different right change and holding delta.
    assert results[False]["contract"]["claims"]["can_claim_rights_transferred"] is False
    assert results[False]["contract"]["rights"]["transfers"] == []
    assert results[True]["contract"]["claims"]["can_claim_rights_transferred"] is True
    assert len(results[True]["contract"]["rights"]["transfers"]) == 1
    assert results[False]["period"]["rights"]["by_credential"] == {}
    assert results[True]["period"]["rights"]["by_credential"]["right:slot"]["transfers_in"] == 1
    assert results[True]["period"]["rights"]["by_credential"]["right:slot"]["holding_delta"] == 1


# ---------------------------------------------------------------------------
# 4. Mutually exclusive conditional income and a later small decision
# ---------------------------------------------------------------------------


def test_mutually_exclusive_conditional_incomes_are_not_summed_as_certain(env):
    room = env.new_room()
    env.set_time(T0)
    with env.use(room):
        create_account("user:payer", owner_type="user", initial_cash=100000.0)
        create_account("user:recipient", owner_type="user", initial_cash=0.0)
        service = _service()
        condition = {
            "op": ">=",
            "left": {"var": "cash:user:payer"},
            "right": 60000.0,
        }
        cids = []
        for i in (1, 2):
            cids.append(
                _create_contract(
                    service,
                    title=f"条件回款 {i}",
                    rules=[
                        _rule(
                            "r_pay",
                            [_transfer("user:payer", "user:recipient", 60000.0)],
                            condition=condition,
                        )
                    ],
                    parties=["user:payer", "user:recipient"],
                    required_signers=["user:payer", "user:recipient"],
                    creator="user:recipient",
                )
            )
        # Both promises are pending; neither is actual income.
        pending_views = [explain_contract(cid, observer="user:recipient") for cid in cids]
        for view in pending_views:
            assert view["actual_totals"]["cash_total"] == 0.0
            assert view["control"]["status"] == "pending_rules"
            pending_rule = view["control"]["next_decision"]
            assert pending_rule["rule_id"] == "r_pay"
            assert pending_rule["condition"]["projection"] == "depends_on_state_not_evaluated"
            assert pending_rule["condition"]["result_at_cutoff"] is None
            assert pending_rule["condition"]["expression"]["left"]["var"] == "cash:user:payer"
        # No explanation counts both future 6 万 as a confirmed +12 万 income.
        pre_blob = json.dumps(pending_views, ensure_ascii=False)
        assert "120000" not in pre_blob
        assert "12 万" not in pre_blob

        # First payment leaves the payer with 4 万; the second condition is false.
        service.run_rules(contract_id=cids[0], actor_id="user:recipient")
        service.run_rules(contract_id=cids[1], actor_id="user:recipient")
        assert _cash("user:recipient") == pytest.approx(60000.0)
        assert _cash("user:payer") == pytest.approx(40000.0)
        first = explain_contract(cids[0], observer="user:recipient")
        second = explain_contract(cids[1], observer="user:recipient")
        conn = get_connection()
        second_event_rows = conn.execute(
            "SELECT event_id FROM events WHERE contract_id = ? "
            "AND lower(event_type) LIKE '%rule_executed%' ORDER BY rowid",
            (cids[1],),
        ).fetchall()
        second_event_id = str(second_event_rows[0]["event_id"])
        period = explain_account_period(
            "user:recipient", observer="user:recipient", from_at=T0, to_at=T2
        )
    with env.use(room):
        second_event = explain_contract_execution(
            cids[1],
            observer="user:recipient",
            execution_event_id=second_event_id,
        )
        second_payer_event = explain_contract_execution(
            cids[1],
            observer="user:payer",
            execution_event_id=second_event_id,
        )
    assert first["actual_totals"]["cash_total"] == pytest.approx(60000.0)
    assert second["actual_totals"]["cash_total"] == 0.0
    assert second_event["condition"]["result"] is False
    # The recipient is a contract party but not the payer: overall condition
    # result is visible; the payer's recorded cash reading is withheld.
    reading = second_event["condition"]["readings"][0]
    assert reading["ref"] == "cash:user:payer"
    assert reading["value"] is None
    assert reading["value_status"] == "insufficient_permission"
    recipient_comparison = second_event["condition"]["recorded_comparisons"][0]
    assert recipient_comparison["left_value"] is None
    assert recipient_comparison["right_value"] is None
    assert recipient_comparison["result"] is None
    assert recipient_comparison["permission"] == "insufficient_permission"
    # Condition false: no transfer was attempted, so no transfer evidence exists.
    assert second_event["transfer_evidence"]["present"] is False
    assert "40000" not in json.dumps(second_event, ensure_ascii=False)
    # The payer (account owner) still sees the real execution-time reading.
    payer_reading = second_payer_event["condition"]["readings"][0]
    assert payer_reading["ref"] == "cash:user:payer"
    assert payer_reading["value"] == pytest.approx(40000.0)
    payer_comparison = second_payer_event["condition"]["recorded_comparisons"][0]
    assert payer_comparison["left_value"] == pytest.approx(40000.0)
    assert payer_comparison["right_value"] == 60000.0
    assert payer_comparison["result"] is False
    assert period["reconciliation"]["cash_delta_period"] == pytest.approx(60000.0)
    assert len(period["flows"]) == 1
