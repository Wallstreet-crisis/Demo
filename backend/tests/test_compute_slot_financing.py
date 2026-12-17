"""P5 compute-window market (part 2): financing, node failure, joint bid and
the public/private/explanation boundary over a financed play.

See ``test_compute_slot_market.py`` for the shared scenario and gap notes.
This file covers:
* entrusted bank direct-pay vs independent loan: same final cash and
  obligations, different ledger paths, contract parties and authorised views;
* the same external node failure under both financing arrangements: atomic
  default with zero half payment, no ghost right, repayment not triggered, and
  the financing choice deciding who bears the 30k loss;
* joint bid by Atlas + Ally (two payers, 95k) with a neutral escrow fixed-pool
  split gated on the delivery contract, short co-investor all-or-nothing
  default, and node failure where contributors bear the loss;
* public/private/inbox/explanation boundaries on a financed play, including
  controller-only account periods and read-only explanation queries.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for path in (SRC, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from compute_slot_fixture import (  # noqa: E402
    ALLY, ATLAS, ATLAS_CASH,
    BANK, BANK_CAP, BANK_EXPOSURE_MARKER,
    BANK_FEE, BANK_OLD_EXPOSURE, CLIENT,
    CLIENT_PRICE, CLUE_MARKER, ESCROW,
    HOLDER, INFO_FEE_MARKER, Market,
    NEWS_ROLES, OLD_LOSS, OLD_PROJECT,
    PUBLIC_DELIVERED_TEXT, PUBLIC_FAILURE_TEXT, PUBLIC_NOT_DELIVERED_TEXT,
    PUBLIC_ONLINE_TEXT, REPAY_MARKER, RETAIL_OFFER,
    T0, T1, T1_20,
    T1_30, T1_40, T2,
    T3, T3_10, T3_15,
    T_END, U_ALLY, U_ATLAS,
    U_BANK, U_HOLDER, U_ORACLE,
    U_RETAIL, U_VECTOR, VECTOR,
    atlas_bid_plan, bank_decision, cash_leg,
    holder_decision, once_rule, right_leg,
    settled_gate, state_fingerprint,
)
from ifrontier.infra.sqlite import db as db_module, schema  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, room_id_var  # noqa: E402
from ifrontier.services import rights as rights_service  # noqa: E402
from ifrontier.services.economic_explain import (  # noqa: E402
    compare_account_paths,
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_role_review,
    explain_settlement_event,
)


NOW_ENV_KEYS = (
    "IF_GAME_EPOCH_UTC",
    "IF_SECONDS_PER_GAME_DAY",
    "IF_GAME_TIME_SPEED_MULTIPLIER",
    "IF_GAME_TIME_PAUSED",
    "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
    "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
    "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
)


# ---------------------------------------------------------------------------
# Room / clock isolation
# ---------------------------------------------------------------------------


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms: list[str] = []

    def new_room(self) -> str:
        rid = f"compute-p5-{uuid4().hex[:12]}"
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
    base = tmp_path / "compute-rooms"

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    for key in NOW_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    # No online model is reachable from this test (messages are created and
    # delivered directly through NewsService, never through a bot tick).
    try:
        from ifrontier.services import commonbot

        monkeypatch.setattr(commonbot, "_llm_decide_from_news", lambda **kw: None, raising=False)
    except Exception:
        pass
    state = _Env(monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


# ---------------------------------------------------------------------------
# Small test helpers
# ---------------------------------------------------------------------------


def _new_market(env: _Env, **kwargs) -> tuple[str, Market]:
    room = env.new_room()
    env.set_time(T0)
    return room, Market(**kwargs)


def _open(
    m: Market,
    *,
    title: str,
    legs,
    parties,
    creator: str,
    rule_id: str = "r1",
    condition=True,
    label: str | None = None,
    memo: str | None = None,
    activate: bool = True,
    signers=None,
):
    return m.open_contract(
        title=title,
        rules=[once_rule(rule_id, legs, condition=condition)],
        parties=list(parties),
        creator=creator,
        label=label,
        memo=memo,
        activate=activate,
        signers=signers,
    )


def _availability(explanation: dict) -> dict[tuple[str, str], dict]:
    return {
        (str(item.get("from")), str(item.get("asset_type"))): item
        for item in explanation.get("transfer_evidence", {}).get("availability", [])
    }



def _assert_no_half_payment(m: Market, cid: str, rule_id: str) -> None:
    """A defaulted rule must have an execution receipt with zero ledger rows."""
    payload = m.executed_rule(cid, rule_id)
    sid = str(payload.get("settlement_event_id") or "")
    assert sid, "executed rule must carry a settlement_event_id"
    assert m.ledger(sid) == [], "defaulted rule must not move any CASH/RIGHT"
    assert m.contract(cid).status == "DEFAULTED"


def _admin_receipts(m: Market, cid: str, rule_id: str) -> dict:
    """Raw stored event evidence (system audit view, before observer redaction)."""
    payload = m.executed_rule(cid, rule_id)
    return {
        "payload": payload,
        "transfer_evidence": payload.get("transfer_evidence") or {},
        "condition_evidence": payload.get("condition_evidence") or {},
    }


def _assert_bank_repayment_view(ex_repay: dict) -> None:
    """A lender is a party to its repayment contract but not to the delivery
    contract whose SETTLED status gates it.  It sees the condition result, its
    own 35k receipt and the redacted status read, not the delivery terms."""
    assert ex_repay["status"] == "ok"
    assert ex_repay["condition"]["result"] is True
    assert ex_repay["claims"]["can_claim_money_arrived"] is True
    assert ex_repay["actual"]["cash_total"] == pytest.approx(BANK_CAP + BANK_FEE)
    recorded = ex_repay["condition"].get("recorded_reads") or []
    status_reads = [r for r in recorded if str(r.get("ref", "")).startswith("contract.status:")]
    assert status_reads, "condition read of the delivery contract status must be recorded"
    assert all(r.get("value") is None for r in status_reads), (
        "lender is not a party to delivery; the status read must be redacted"
    )
    assert ex_repay["coverage"]["redacted"] is True



# ===========================================================================
# 2. Financing: entrusted bank direct-pay vs independent loan
# ===========================================================================


def _financed_success_play(env: _Env, *, mode: str):
    """Vector publicly bids 85k; Atlas raises to 90k using a 30k bank facility.

    ``mode='entrusted'``: bank pays 30k directly to the holder in the closing
    contract (Atlas pays 60k).  ``mode='independent'``: bank first lends 30k to
    Atlas, then Atlas pays 90k to the holder.  Both repay 35k only if the client
    delivery contract is SETTLED.
    """
    assert mode in {"entrusted", "independent"}
    room, m = _new_market(env)
    m.publish_opening()
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)

    holder_pre = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
            {"buyer": "Vector", "price": 85000.0},
        ]
    )
    assert holder_pre["decision"] == "ACCEPT" and holder_pre["buyer"] == "Vector"
    atlas_plan = atlas_bid_plan(
        own_cash=m.cash(ATLAS),
        visible_holder_best=85000.0,
        rival_intel=None,
    )
    assert atlas_plan["decision"] == "BID" and atlas_plan["bid"] == 90000.0
    assert atlas_plan["needs_financing"] is True
    assert atlas_plan["requested_financing"] == BANK_CAP
    bank_dec = bank_decision(
        old_exposure=BANK_OLD_EXPOSURE,
        available_cash=m.cash(BANK),
        requested=atlas_plan["requested_financing"],
        visible_public_bid=85000.0,
    )
    assert bank_dec["decision"] == "APPROVE"
    assert bank_dec["principal"] == BANK_CAP and bank_dec["repayment"] == BANK_CAP + BANK_FEE
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=90000.0, at=T1)

    holder_final = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": 90000.0},
            {"buyer": "Vector", "price": 85000.0},
        ]
    )
    assert holder_final["decision"] == "ACCEPT" and holder_final["buyer"] == "Atlas"
    assert holder_final["price"] == 90000.0
    m.decisions.update(
        {"holder_pre": holder_pre, "atlas_plan": atlas_plan, "bank": bank_dec, "holder_final": holder_final}
    )

    env.set_time(T1_20)
    loan = None
    if mode == "independent":
        loan = _open(
            m,
            title="independent loan (bank -> atlas)",
            rule_id="r_loan",
            label="loan",
            parties=[U_BANK, U_ATLAS],
            creator=U_BANK,
            legs=[cash_leg(BANK, ATLAS, BANK_CAP)],
            memo="独立借款：放款后还款义务独立存在；但本夹具的还款触发仍绑定客户交付结果。",
        )
        m.run(loan, U_BANK)

    if mode == "entrusted":
        closing = _open(
            m,
            title="window purchase (bank direct-pay)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_BANK, U_HOLDER],
            creator=U_ATLAS,
            legs=[
                cash_leg(ATLAS, HOLDER, ATLAS_CASH),
                cash_leg(BANK, HOLDER, BANK_CAP),
                right_leg(HOLDER, ATLAS, m.right_id),
            ],
        )
    else:
        closing = _open(
            m,
            title="window purchase (independent loan)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_HOLDER],
            creator=U_ATLAS,
            legs=[
                cash_leg(ATLAS, HOLDER, 90000.0),
                right_leg(HOLDER, ATLAS, m.right_id),
            ],
        )
    env.set_time(T1_40)
    m.run(closing, U_ATLAS)

    # Delivery and the conditional repayment promise both exist before the
    # client pays; the repayment is ACTIVE but its condition is still false.
    env.set_time(T2)
    m.publish_node_status(online=True, at=T2)
    delivery = _open(
        m,
        title="client delivery",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[
            cash_leg(CLIENT, ATLAS, CLIENT_PRICE),
            right_leg(ATLAS, CLIENT, m.right_id),
        ],
    )
    repayment = _open(
        m,
        title="loan repayment (conditional on client delivery)",
        rule_id="r_repay",
        label="repayment",
        parties=[U_ATLAS, U_BANK],
        creator=U_BANK,
        condition=settled_gate(delivery),
        legs=[cash_leg(ATLAS, BANK, BANK_CAP + BANK_FEE)],
        memo="仅在客户交付合约 SETTLED 时偿还；未约定无条件追索。",
    )
    env.set_time(T1_40)
    pending = explain_contract(repayment, observer=U_BANK)
    assert pending["status"] == "ok"
    assert pending["control"]["status"] == "pending_rules"
    assert pending["executed_count"] == 0
    assert pending["claims"]["can_claim_money_arrived"] is False

    env.set_time(T3)
    m.run(delivery, U_ATLAS)
    m.publish_delivery_result(delivery_cid=delivery, at=T3)
    env.set_time(T3_15)
    m.run(repayment, U_BANK)
    return {
        "room": room,
        "market": m,
        "closing": closing,
        "delivery": delivery,
        "repayment": repayment,
        "loan": loan,
    }


def test_financing_entrusted_and_independent_share_success_but_not_paths(env):
    entrusted = _financed_success_play(env, mode="entrusted")
    m_e, closing_e, repayment_e = entrusted["market"], entrusted["closing"], entrusted["repayment"]
    delivery_e = entrusted["delivery"]
    expected_cash = {
        ATLAS: 115000.0,      # 60 - 60 + 150 - 35
        BANK: 125000.0,       # 120 - 30 + 35
        HOLDER: 90000.0,
        CLIENT: 10000.0,
        VECTOR: 100000.0,
        ESCROW: 5000.0,
        OLD_PROJECT: 0.0,
        ALLY: 50000.0,
    }
    assert m_e.cash_map(expected_cash) == expected_cash
    assert m_e.right_row()["holder_id"] == CLIENT and int(m_e.right_row()["version"]) == 3
    assert m_e.contract(closing_e).status == "SETTLED"
    assert m_e.contract(repayment_e).status == "SETTLED"
    assert entrusted["loan"] is None
    entrusted_closing_sid = m_e.settlement_id(closing_e, "r_close")
    # Two separate holder legs keep separate ledger rows (60k from Atlas,
    # 30k from the bank); each leg is counted once.
    assert m_e.cash_ledger_for(entrusted_closing_sid) == [
        (ATLAS, -60000.0),
        (BANK, -30000.0),
        (HOLDER, 30000.0),
        (HOLDER, 60000.0),
    ]
    # Bank direct-pay appears as one leg of the closing; no loan contract exists.
    entrusted_bank_ledger = [
        (row["event_id"], row["account_id"], round(float(row["delta"]), 2))
        for row in m_e.ledger()
        if row["asset_type"] == "CASH"
        and row["account_id"] in {BANK, ATLAS}
        and row["event_id"] != m_e.settlement_id(entrusted["delivery"], "r_deliver")
    ]
    assert any(account == BANK and delta == -30000.0 for _eid, account, delta in entrusted_bank_ledger)
    assert any(account == BANK and delta == 35000.0 for _eid, account, delta in entrusted_bank_ledger)
    # Capture everything needed from the entrusted room before creating the
    # independent room (each room has its own SQLite file behind room_id_var).
    e_cash = m_e.cash_map(expected_cash)
    e_ledger_events = {row["event_id"] for row in m_e.ledger()}
    e_public = m_e.public_text()
    e_inbox = {
        role: m_e.inbox_text(role) for role in (U_BANK, U_ATLAS, U_VECTOR, U_HOLDER)
    }
    env.set_time(T_END)
    ex_bank_close = explain_contract_execution(closing_e, observer=U_BANK, rule_id="r_close")
    assert ex_bank_close["status"] == "ok"
    assert ex_bank_close["actual"]["cash_total"] == pytest.approx(90000.0)
    assert ex_bank_close["claims"]["can_claim_money_arrived"] is True
    assert ex_bank_close["claims"]["can_claim_rights_transferred"] is True
    avail_bank_close = _availability(ex_bank_close)
    assert avail_bank_close[(BANK, "CASH")]["available"] == pytest.approx(120000.0)
    assert avail_bank_close[(BANK, "CASH")]["reason"] == "ok"
    assert avail_bank_close[(ATLAS, "CASH")]["available"] is None
    assert avail_bank_close[(ATLAS, "CASH")]["permission"] == "insufficient_permission"
    assert avail_bank_close[(HOLDER, "RIGHT")]["available"] is None
    e_bank_period = explain_account_period(BANK, observer=U_BANK, from_at=T0, to_at=T_END)
    e_denied_period = explain_account_period(BANK, observer=U_ATLAS, from_at=T0, to_at=T_END)
    ex_repay_e = explain_contract_execution(repayment_e, observer=U_BANK, rule_id="r_repay")
    _assert_bank_repayment_view(ex_repay_e)
    # The entrusted bank cannot read the delivery contract merely because it is
    # a party to the closing and repayment contracts.
    assert explain_contract(delivery_e, observer=U_BANK)["status"] == "denied"

    independent = _financed_success_play(env, mode="independent")
    m_i, closing_i, repayment_i, loan_i = (
        independent["market"],
        independent["closing"],
        independent["repayment"],
        independent["loan"],
    )
    delivery_i = independent["delivery"]
    assert m_i.cash_map(expected_cash) == expected_cash
    assert m_i.right_row()["holder_id"] == CLIENT and int(m_i.right_row()["version"]) == 3
    assert m_i.contract(closing_i).status == "SETTLED"
    assert m_i.contract(repayment_i).status == "SETTLED"
    assert m_i.contract(loan_i).status == "SETTLED"
    loan_sid = m_i.settlement_id(loan_i, "r_loan")
    assert m_i.cash_ledger_for(loan_sid) == [(ATLAS, 30000.0), (BANK, -30000.0)]
    independent_closing_sid = m_i.settlement_id(closing_i, "r_close")
    assert m_i.cash_ledger_for(independent_closing_sid) == [(ATLAS, -90000.0), (HOLDER, 90000.0)]
    i_cash = m_i.cash_map(expected_cash)
    i_ledger_events = {row["event_id"] for row in m_i.ledger()}
    i_public = m_i.public_text()

    # Same final balances and obligations, but the ledger paths differ: the
    # entrusted bank paid the seller directly (one closing event, 3 cash legs);
    # the independent bank disbursed to Atlas first (loan event + 2-leg closing).
    assert e_cash == i_cash == expected_cash
    assert entrusted_closing_sid != independent_closing_sid
    assert len([r for r in m_i.ledger() if r["event_id"] == loan_sid]) == 2
    assert loan_sid in i_ledger_events and loan_sid not in e_ledger_events
    assert entrusted_closing_sid in e_ledger_events and entrusted_closing_sid not in i_ledger_events
    assert independent_closing_sid in i_ledger_events and independent_closing_sid not in e_ledger_events

    # ---- explanation: same outcome, different authorised views -----------
    env.set_time(T_END)
    # Independent: the lender is not a party to the buyer's purchase contract.
    denied_closing = explain_contract(closing_i, observer=U_BANK)
    assert denied_closing["status"] == "denied"
    assert denied_closing == explain_contract(str(uuid4()), observer=U_BANK)
    denied_blob = json.dumps(denied_closing, ensure_ascii=False)
    for secret in ("independent loan", "90000", "client delivery", U_ATLAS):
        assert secret not in denied_blob
    # The lender is a party to its loan and repayment contracts.
    ex_bank_loan = explain_contract_execution(loan_i, observer=U_BANK, rule_id="r_loan")
    assert ex_bank_loan["status"] == "ok"
    assert ex_bank_loan["actual"]["cash_total"] == pytest.approx(BANK_CAP)
    assert ex_bank_loan["claims"]["cash_paid_by"] == [BANK]
    assert ex_bank_loan["claims"]["cash_arrived_for"] == [ATLAS]
    assert ex_bank_loan["claims"]["can_claim_money_arrived"] is True
    ex_atlas_loan = explain_contract_execution(loan_i, observer=U_ATLAS, rule_id="r_loan")
    assert ex_atlas_loan["claims"]["can_claim_money_arrived"] is True
    assert _availability(ex_atlas_loan)[(BANK, "CASH")]["permission"] == "insufficient_permission"

    # Repayment is gated on the delivery contract.  The bank may read its own
    # repayment receipt (condition result + its 35k), but the delivery terms
    # themselves are not its contract; the status read is redacted.
    ex_repay_i = explain_contract_execution(repayment_i, observer=U_BANK, rule_id="r_repay")
    _assert_bank_repayment_view(ex_repay_i)
    assert explain_contract(delivery_i, observer=U_BANK)["status"] == "denied"

    # Bank account period: same +5,000 net, different flows; only bank/controller.
    bank_period_i = explain_account_period(BANK, observer=U_BANK, from_at=T0, to_at=T_END)
    assert e_bank_period["reconciliation"]["cash_delta_period"] == pytest.approx(5000.0)
    assert bank_period_i["reconciliation"]["cash_delta_period"] == pytest.approx(5000.0)
    assert e_bank_period["reconciliation"]["cash_closing"] == pytest.approx(125000.0)
    e_flows = sorted(item["delta_cash"] for item in e_bank_period["flows"])
    i_flows = sorted(item["delta_cash"] for item in bank_period_i["flows"])
    assert e_flows == [-30000.0, 35000.0] == i_flows  # same cash amounts, different counterparty
    assert e_denied_period["status"] == "denied"

    # Public feed carries only public facts: the public 85k bid, node status,
    # delivery confirmation; never the old exposure, private 90k offer, fee or
    # repayment terms.
    assert "85000" in e_public  # Vector's public bid
    assert PUBLIC_ONLINE_TEXT in e_public and PUBLIC_DELIVERED_TEXT in e_public
    for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "90000", "60000", "35000", "30000", "120000"):
        assert needle not in e_public, f"public feed leaked {needle!r}"
    assert BANK_EXPOSURE_MARKER in e_inbox[U_BANK]
    assert BANK_EXPOSURE_MARKER not in e_inbox[U_ATLAS]
    assert BANK_EXPOSURE_MARKER not in e_inbox[U_VECTOR]
    assert "Atlas 出价 90000" in e_inbox[U_HOLDER]
    assert "Atlas 出价 90000" not in e_public
    assert "Atlas 出价 90000" not in e_inbox[U_VECTOR]
    assert "35000" not in e_inbox[U_HOLDER]  # holder never sees the repayment terms
    # Same public-facing bid in both worlds; the rest of the public feed is the
    # same facts too (online + delivered); no private amount differs publicly.
    for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "90000", "60000", "35000"):
        assert needle not in i_public, f"public feed leaked {needle!r}"




# ===========================================================================
# 3. Node failure: atomic default under both financing arrangements
# ===========================================================================


def _node_failure_play(env: _Env, *, mode: str):
    room, m = _new_market(env)
    m.publish_opening()
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)

    plan = atlas_bid_plan(own_cash=m.cash(ATLAS), visible_holder_best=85000.0)
    assert plan["bid"] == 90000.0 and plan["needs_financing"] is True
    bank_dec = bank_decision(
        old_exposure=BANK_OLD_EXPOSURE,
        available_cash=m.cash(BANK),
        requested=plan["requested_financing"],
        visible_public_bid=85000.0,
    )
    assert bank_dec["decision"] == "APPROVE"
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=90000.0, at=T1)
    m.decisions.update({"atlas_plan": plan, "bank": bank_dec})

    env.set_time(T1_20)
    loan = None
    if mode == "independent":
        loan = _open(
            m,
            title="independent loan (bank -> atlas)",
            rule_id="r_loan",
            label="loan",
            parties=[U_BANK, U_ATLAS],
            creator=U_BANK,
            legs=[cash_leg(BANK, ATLAS, BANK_CAP)],
        )
        m.run(loan, U_BANK)

    if mode == "entrusted":
        closing = _open(
            m,
            title="window purchase (bank direct-pay)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_BANK, U_HOLDER],
            creator=U_ATLAS,
            legs=[
                cash_leg(ATLAS, HOLDER, ATLAS_CASH),
                cash_leg(BANK, HOLDER, BANK_CAP),
                right_leg(HOLDER, ATLAS, m.right_id),
            ],
        )
    else:
        closing = _open(
            m,
            title="window purchase (independent loan)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_HOLDER],
            creator=U_ATLAS,
            legs=[cash_leg(ATLAS, HOLDER, 90000.0), right_leg(HOLDER, ATLAS, m.right_id)],
        )
    delivery = _open(
        m,
        title="client delivery",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m.right_id)],
    )
    repayment = _open(
        m,
        title="loan repayment (conditional on client delivery)",
        rule_id="r_repay",
        label="repayment",
        parties=[U_ATLAS, U_BANK],
        creator=U_BANK,
        condition=settled_gate(delivery),
        legs=[cash_leg(ATLAS, BANK, BANK_CAP + BANK_FEE)],
    )

    # External node failure: capacity is cancelled and publicly announced.
    env.set_time(T2)
    m.publish_node_status(online=False, at=T2)

    env.set_time(T3)
    m.run(closing, U_ATLAS)
    m.run(delivery, U_ATLAS)
    m.run(repayment, U_BANK)
    m.publish_delivery_result(delivery_cid=delivery, at=T3)

    # The bank's private old-project exposure materialises as an external loss
    # (host-side fact; it is not a compute-rule branch).
    env.set_time(T3_10)
    old_loss = _open(
        m,
        title="old project loss (external settlement)",
        rule_id="r_old",
        label="old_loss",
        parties=[U_BANK, OLD_PROJECT],
        creator=U_BANK,
        legs=[cash_leg(BANK, OLD_PROJECT, OLD_LOSS)],
    )
    m.run(old_loss, U_BANK)
    return {
        "room": room,
        "market": m,
        "closing": closing,
        "delivery": delivery,
        "repayment": repayment,
        "loan": loan,
        "old_loss": old_loss,
    }


def test_node_failure_defaults_atomically_and_financing_mode_decides_loss_bearer(env):
    entrusted = _node_failure_play(env, mode="entrusted")
    m_e = entrusted["market"]
    closing_e, delivery_e, repayment_e = (
        entrusted["closing"],
        entrusted["delivery"],
        entrusted["repayment"],
    )
    # Right was cancelled (v1 -> v2) and never transferred.
    assert m_e.right_row()["status"] == "CANCELLED" and int(m_e.right_row()["version"]) == 2
    assert m_e.right_row()["holder_id"] == HOLDER
    assert [e["event_type"] for e in m_e.right_events()] == ["ISSUED", "CANCELLED"]

    # Closing, delivery both defaulted atomically: zero ledger rows, zero cash,
    # no right movement.  Repayment's condition is false and it is not run.
    for cid, rule_id in ((closing_e, "r_close"), (delivery_e, "r_deliver")):
        _assert_no_half_payment(m_e, cid, rule_id)
        assert m_e.settlement_id(cid, rule_id) not in {r["event_id"] for r in m_e.ledger()}
    assert m_e.contract(repayment_e).status == "ACTIVE"
    repay_payload = m_e.rule_payloads(repayment_e)[-1]["payload"]
    assert repay_payload["executed"] is False and repay_payload["reason"] == "condition false"
    assert m_e.contract_state(repayment_e)["runs"] == {}
    assert m_e.cash_map(
        [ATLAS, BANK, HOLDER, VECTOR, CLIENT, OLD_PROJECT, ESCROW, ALLY]
    ) == {
        ATLAS: 60000.0,       # entrusted bank never paid; Atlas never paid
        BANK: 90000.0,        # 120 - 30 old-project loss
        HOLDER: 0.0,
        VECTOR: 100000.0,
        CLIENT: 160000.0,
        OLD_PROJECT: 30000.0,
        ESCROW: 5000.0,
        ALLY: 50000.0,
    }
    assert m_e.contract(entrusted["old_loss"]).status == "SETTLED"

    # System audit view (raw stored evidence) can reconstruct the true cause.
    raw_close = _admin_receipts(m_e, closing_e, "r_close")
    raw_avail = {
        (item["from"], item["asset_type"]): item
        for item in raw_close["transfer_evidence"].get("availability", [])
    }
    assert raw_avail[(HOLDER, "RIGHT")]["reason"] == "right_cancelled"
    assert raw_close["payload"]["executed"] is True
    assert raw_close["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    assert raw_close["transfer_evidence"]["scaled_legs"] == []

    # Holder (owner of the right availability) sees the true lock/cancel cause;
    # Atlas (only controls its own cash) gets its own cash read but the holder's
    # availability reason is redacted, not leaked.
    env.set_time(T_END)
    ex_holder = explain_contract_execution(closing_e, observer=U_HOLDER, rule_id="r_close")
    assert ex_holder["status"] == "ok"
    assert ex_holder["claims"]["can_claim_money_arrived"] is False
    assert ex_holder["claims"]["can_claim_rights_transferred"] is False
    assert ex_holder["actual"]["state"] == "executed_zero_paid"
    assert ex_holder["actual"]["cash_total"] == 0.0
    assert ex_holder["formula"]["cash_total"] == pytest.approx(90000.0)
    assert "right_cancelled" in ex_holder["default_evidence"]["reason_codes"]
    assert _availability(ex_holder)[(HOLDER, "RIGHT")]["reason"] == "right_cancelled"
    assert _availability(ex_holder)[(ATLAS, "CASH")]["permission"] == "insufficient_permission"

    ex_atlas = explain_contract_execution(closing_e, observer=U_ATLAS, rule_id="r_close")
    assert ex_atlas["status"] == "ok"
    assert ex_atlas["claims"]["can_claim_money_arrived"] is False
    assert ex_atlas["actual"]["cash_total"] == 0.0
    assert ex_atlas["formula"]["cash_total"] == pytest.approx(90000.0)
    assert _availability(ex_atlas)[(ATLAS, "CASH")]["available"] == pytest.approx(60000.0)
    assert _availability(ex_atlas)[(HOLDER, "RIGHT")]["available"] is None
    assert "insufficient_permission" in ex_atlas["default_evidence"]["reason_codes"]
    assert "right_cancelled" not in ex_atlas["default_evidence"]["reason_codes"]
    assert "right_cancelled" not in ex_atlas["default_evidence"].get("summary", "")
    atlas_blob = json.dumps(
        {k: v for k, v in ex_atlas.items() if k not in {"recorded_claims"}}, ensure_ascii=False
    )
    assert "right_cancelled" not in atlas_blob

    # Delivery default: Atlas never acquired the window (the closing defaulted),
    # so the right leg's source project:atlas has no right (right_not_held).
    # Atlas controls that account and sees the reason; the client's cash
    # availability is redacted.
    ex_del_delivery = explain_contract_execution(delivery_e, observer=U_ATLAS, rule_id="r_deliver")
    assert ex_del_delivery["actual"]["cash_total"] == 0.0
    assert "right_not_held" in ex_del_delivery["default_evidence"]["reason_codes"]
    assert _availability(ex_del_delivery)[(CLIENT, "CASH")]["permission"] == "insufficient_permission"

    # Repayment: condition false, no attempt, no payment, still pending.
    ex_repay = explain_contract_execution(repayment_e, observer=U_BANK, rule_id="r_repay")
    assert ex_repay["status"] == "ok"
    assert ex_repay["execution"]["executed"] is False
    assert ex_repay["execution"]["execution_state"] == "condition_false"
    assert ex_repay["condition"]["result"] is False
    assert ex_repay["actual"]["state"] == "not_attempted"
    assert ex_repay["formula"]["status"] == "not_incurred"
    assert ex_repay["claims"]["can_claim_money_arrived"] is False
    assert m_e.contract(repayment_e).status == "ACTIVE"
    # Capture the entrusted room's final facts before creating the independent room.
    e_bank_final = m_e.cash(BANK)
    e_atlas_final = m_e.cash(ATLAS)
    e_public = m_e.public_text()

    # Independent loan: the bank had already disbursed 30k before the failure.
    independent = _node_failure_play(env, mode="independent")
    m_i = independent["market"]
    closing_i, delivery_i, repayment_i, loan_i = (
        independent["closing"],
        independent["delivery"],
        independent["repayment"],
        independent["loan"],
    )
    assert m_i.right_row()["status"] == "CANCELLED" and int(m_i.right_row()["version"]) == 2
    assert m_i.contract(loan_i).status == "SETTLED"
    assert m_i.cash_map(
        [ATLAS, BANK, HOLDER, VECTOR, CLIENT, OLD_PROJECT, ESCROW, ALLY]
    ) == {
        ATLAS: 90000.0,       # kept the 30k loan proceeds; closing never paid
        BANK: 60000.0,        # 120 - 30 loan - 30 old loss; 35k repayment never came
        HOLDER: 0.0,
        VECTOR: 100000.0,
        CLIENT: 160000.0,
        OLD_PROJECT: 30000.0,
        ESCROW: 5000.0,
        ALLY: 50000.0,
    }
    for cid, rule_id in ((closing_i, "r_close"), (delivery_i, "r_deliver")):
        _assert_no_half_payment(m_i, cid, rule_id)
    assert m_i.contract(repayment_i).status == "ACTIVE"
    assert m_i.contract_state(repayment_i)["runs"] == {}
    loan_sid = m_i.settlement_id(loan_i, "r_loan")
    assert m_i.cash_ledger_for(loan_sid) == [(ATLAS, 30000.0), (BANK, -30000.0)]
    # Only the actual loan and the external old loss moved money; no ghost debit.
    moved = sorted(
        (row["account_id"], round(float(row["delta"]), 2))
        for row in m_i.ledger()
        if row["asset_type"] == "CASH"
    )
    expected_moved = sorted(
        [
            (ATLAS, 30000.0),
            (BANK, -30000.0),
            (BANK, -30000.0),
            (OLD_PROJECT, 30000.0),
        ]
    )
    assert moved == expected_moved

    env.set_time(T_END)
    ex_bank_loan = explain_contract_execution(loan_i, observer=U_BANK, rule_id="r_loan")
    assert ex_bank_loan["actual"]["cash_total"] == pytest.approx(30000.0)
    assert ex_bank_loan["claims"]["can_claim_money_arrived"] is True
    assert ex_bank_loan["claims"]["cash_arrived_for"] == [ATLAS]
    assert ex_bank_loan["claims"]["cash_paid_by"] == [BANK]
    assert ex_bank_loan["claims"]["can_claim_rights_transferred"] is False
    ex_bank_repay = explain_contract_execution(repayment_i, observer=U_BANK, rule_id="r_repay")
    assert ex_bank_repay["execution"]["execution_state"] == "condition_false"
    assert ex_bank_repay["claims"]["can_claim_money_arrived"] is False
    # The independent lender cannot read the buyer's closing contract.
    assert explain_contract(closing_i, observer=U_BANK)["status"] == "denied"

    # Same initial state and the same external failure; the financing
    # arrangement chosen before the failure decides who bears the 30k loss:
    # entrusted bank = -30k old loss only; independent bank = -30k loan -30k old.
    assert e_bank_final - 120000.0 == pytest.approx(-30000.0)
    assert e_atlas_final - 60000.0 == pytest.approx(0.0)
    assert m_i.cash(BANK) - 120000.0 == pytest.approx(-60000.0)
    assert m_i.cash(ATLAS) - 60000.0 == pytest.approx(30000.0)

    # Public feed: failure + no-delivery confirmed; private markers absent.
    for public_text in (e_public, m_i.public_text()):
        assert PUBLIC_FAILURE_TEXT in public_text
        assert PUBLIC_NOT_DELIVERED_TEXT in public_text
        assert PUBLIC_DELIVERED_TEXT not in public_text
        for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "90000", "60000", "30000", "35000"):
            assert needle not in public_text, f"public feed leaked {needle!r}"




# ===========================================================================
# 6. Joint bid, fixed-pool split, short co-investor, node failure
# ===========================================================================


def _joint_success_play(env: _Env, *, ally_cash: float = 50000.0, node_online: bool = True):
    room, m = _new_market(env, cash_overrides={ALLY: ally_cash})
    m.publish_opening(vector_ceiling=90000.0)
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=90000.0, at=T1, public=True)
    joint_bid = 95000.0
    m.send_offer(buyer="Atlas+Ally joint bid", buyer_actor=U_ATLAS, price=joint_bid, at=T1)
    joint_visible = [
        {"buyer": "Retail", "price": RETAIL_OFFER},
        {"buyer": "Vector", "price": 90000.0},
        {"buyer": "Atlas+Ally joint bid", "price": joint_bid},
    ]
    holder_dec = holder_decision(firm_offers=joint_visible)
    assert holder_dec["decision"] == "ACCEPT"
    assert holder_dec["buyer"] == "Atlas+Ally joint bid" and holder_dec["price"] == joint_bid
    m.decisions["holder"] = holder_dec

    # Two payers fund the same 95k closing rule; the right moves only if both
    # legs are fully available (all-or-nothing).
    joint = _open(
        m,
        title="joint bid purchase (Atlas 50k + Ally 45k)",
        rule_id="r_close",
        label="joint",
        parties=[U_ATLAS, U_ALLY, U_HOLDER],
        creator=U_ATLAS,
        legs=[
            cash_leg(ATLAS, HOLDER, 50000.0),
            cash_leg(ALLY, HOLDER, 45000.0),
            right_leg(HOLDER, ATLAS, m.right_id),
        ],
    )
    env.set_time(T1_30)
    m.run(joint, U_ATLAS)

    # Delivery pays into a neutral escrow pool; the fixed split is a separate
    # conditional contract gated on the delivery contract being SETTLED.
    delivery = _open(
        m,
        title="client delivery (payment to escrow pool)",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[cash_leg(CLIENT, ESCROW, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m.right_id)],
    )
    distribution = _open(
        m,
        title="fixed-pool revenue split (Ally 60k / Atlas 90k)",
        rule_id="r_split",
        label="distribution",
        parties=[ESCROW, U_ALLY, U_ATLAS],
        creator=ESCROW,
        condition=settled_gate(delivery),
        legs=[cash_leg(ESCROW, ALLY, 60000.0), cash_leg(ESCROW, ATLAS, 90000.0)],
    )
    env.set_time(T2)
    m.publish_node_status(online=node_online, at=T2)
    env.set_time(T3)
    m.run(delivery, U_ATLAS)
    m.publish_delivery_result(delivery_cid=delivery, at=T3)
    env.set_time(T3_10)
    m.run(distribution, U_ALLY)
    return {
        "room": room,
        "market": m,
        "joint": joint,
        "delivery": delivery,
        "distribution": distribution,
        "decisions": dict(m.decisions),
    }


def test_joint_bid_is_atomic_and_fixed_pool_split_is_conditional(env):
    # ---- success: both contributors fund, client pays pool, fixed split ------
    success = _joint_success_play(env, ally_cash=50000.0, node_online=True)
    m = success["market"]
    joint, delivery, distribution = (
        success["joint"],
        success["delivery"],
        success["distribution"],
    )
    assert m.contract(joint).status == "SETTLED"
    assert m.contract(delivery).status == "SETTLED"
    assert m.contract(distribution).status == "SETTLED"
    assert m.right_row()["holder_id"] == CLIENT and int(m.right_row()["version"]) == 3
    joint_sid = m.settlement_id(joint, "r_close")
    assert m.cash_ledger_for(joint_sid) == [
        (ALLY, -45000.0),
        (ATLAS, -50000.0),
        (HOLDER, 45000.0),
        (HOLDER, 50000.0),
    ]
    assert m.cash_map([ATLAS, ALLY, HOLDER, VECTOR, CLIENT, ESCROW]) == {
        ATLAS: 100000.0,   # 60 - 50 + 90 split; delivery paid pool, not Atlas
        ALLY: 65000.0,     # 50 - 45 + 60 split
        HOLDER: 95000.0,
        VECTOR: 100000.0,
        CLIENT: 10000.0,
        ESCROW: 5000.0,    # 5 initial + 150 in - 60 - 90 out
    }
    delivery_sid = m.settlement_id(delivery, "r_deliver")
    assert m.cash_ledger_for(delivery_sid) == [(CLIENT, -150000.0), (ESCROW, 150000.0)]
    split_sid = m.settlement_id(distribution, "r_split")
    assert m.cash_ledger_for(split_sid) == [
        (ESCROW, -90000.0),
        (ESCROW, -60000.0),
        (ALLY, 60000.0),
        (ATLAS, 90000.0),
    ]

    env.set_time(T_END)
    ex_dist_ally = explain_contract_execution(distribution, observer=U_ALLY, rule_id="r_split")
    assert ex_dist_ally["status"] == "ok"
    assert ex_dist_ally["execution"]["executed"] is True
    assert ex_dist_ally["condition"]["result"] is True
    assert ex_dist_ally["claims"]["can_claim_money_arrived"] is True
    assert ex_dist_ally["claims"]["cash_arrived_for"] == [ALLY, ATLAS]
    assert ex_dist_ally["actual"]["cash_total"] == pytest.approx(150000.0)
    assert _availability(ex_dist_ally)[(ESCROW, "CASH")]["permission"] == "insufficient_permission"
    ex_dist_escrow = explain_contract_execution(distribution, observer=ESCROW, rule_id="r_split")
    assert ex_dist_escrow["status"] == "ok"
    assert _availability(ex_dist_escrow)[(ESCROW, "CASH")]["available"] == pytest.approx(155000.0)
    assert _availability(ex_dist_escrow)[(ESCROW, "CASH")]["reason"] == "ok"
    # Public feed: the public 90k Vector bid is visible; the 95k joint bid, the
    # 50k/45k contributions and the 60k/90k split are private contract terms.
    public_text = m.public_text()
    assert "90000" in public_text
    for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "95000", "50000", "45000", "60000"):
        assert needle not in public_text, f"public feed leaked {needle!r}"
    assert "Atlas+Ally joint bid" not in public_text
    assert "Atlas+Ally joint bid" in m.inbox_text(U_HOLDER)
    assert "fixed-pool" not in public_text

    # ---- short co-investor: whole closing defaults, no half payment ----------
    short = _joint_success_play(env, ally_cash=40000.0, node_online=True)
    m_s, joint_s, delivery_s, distribution_s = (
        short["market"],
        short["joint"],
        short["delivery"],
        short["distribution"],
    )
    _assert_no_half_payment(m_s, joint_s, "r_close")
    assert m_s.right_row()["holder_id"] == HOLDER and int(m_s.right_row()["version"]) == 1
    assert m_s.cash_map([ATLAS, ALLY, HOLDER, ESCROW, CLIENT]) == {
        ATLAS: 60000.0,
        ALLY: 40000.0,
        HOLDER: 0.0,
        ESCROW: 5000.0,
        CLIENT: 160000.0,
    }
    raw_short = _admin_receipts(m_s, joint_s, "r_close")
    raw_avail = {
        (item["from"], item["asset_type"]): item
        for item in raw_short["transfer_evidence"].get("availability", [])
    }
    assert raw_avail[(ALLY, "CASH")]["required"] == pytest.approx(45000.0)
    assert raw_avail[(ALLY, "CASH")]["available"] == pytest.approx(40000.0)
    assert raw_avail[(ALLY, "CASH")]["reason"] == "insufficient_cash"
    assert raw_avail[(ATLAS, "CASH")]["reason"] == "ok"
    assert raw_short["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    assert raw_short["transfer_evidence"]["scaled_legs"] == []
    # Delivery cannot settle without the right; escrow never receives client cash.
    _assert_no_half_payment(m_s, delivery_s, "r_deliver")
    deliver_payload = m_s.rule_payloads(delivery_s)[-1]["payload"]
    assert deliver_payload["executed"] is True
    split_payload = m_s.rule_payloads(distribution_s)[-1]["payload"]
    assert split_payload["executed"] is False and split_payload["reason"] == "condition false"
    assert m_s.cash(ESCROW) == 5000.0 and m_s.cash(CLIENT) == 160000.0

    env.set_time(T_END)
    ex_ally = explain_contract_execution(joint_s, observer=U_ALLY, rule_id="r_close")
    assert ex_ally["status"] == "ok"
    assert ex_ally["actual"]["cash_total"] == 0.0
    assert ex_ally["claims"]["can_claim_money_arrived"] is False
    ally_avail = _availability(ex_ally)
    assert ally_avail[(ALLY, "CASH")]["available"] == pytest.approx(40000.0)
    assert ally_avail[(ALLY, "CASH")]["reason"] == "insufficient_cash"
    assert "insufficient_cash" in ex_ally["default_evidence"]["reason_codes"]
    ex_atlas = explain_contract_execution(joint_s, observer=U_ATLAS, rule_id="r_close")
    atlas_avail = _availability(ex_atlas)
    assert atlas_avail[(ATLAS, "CASH")]["available"] == pytest.approx(60000.0)
    assert atlas_avail[(ALLY, "CASH")]["available"] is None
    assert atlas_avail[(ALLY, "CASH")]["permission"] == "insufficient_permission"
    assert "insufficient_permission" in ex_atlas["default_evidence"]["reason_codes"]
    assert "insufficient_cash" not in ex_atlas["default_evidence"]["reason_codes"]

    # ---- node failure after the joint purchase: contributors bear the loss ---
    failed = _joint_success_play(env, ally_cash=50000.0, node_online=False)
    m_f, joint_f, delivery_f, distribution_f = (
        failed["market"],
        failed["joint"],
        failed["delivery"],
        failed["distribution"],
    )
    assert m_f.contract(joint_f).status == "SETTLED"  # bought before the failure
    assert m_f.right_row()["status"] == "CANCELLED" and int(m_f.right_row()["version"]) == 3
    _assert_no_half_payment(m_f, delivery_f, "r_deliver")
    split_payload_f = m_f.rule_payloads(distribution_f)[-1]["payload"]
    assert split_payload_f["executed"] is False and split_payload_f["reason"] == "condition false"
    assert m_f.cash_map([ATLAS, ALLY, HOLDER, CLIENT, ESCROW, VECTOR]) == {
        ATLAS: 10000.0,   # 60 - 50; no revenue
        ALLY: 5000.0,     # 50 - 45; no revenue
        HOLDER: 95000.0,
        CLIENT: 160000.0,
        ESCROW: 5000.0,
        VECTOR: 100000.0,
    }
    # No half payment to contributors, no client charge, no split from an empty pool.
    assert m_f.contract(distribution_f).status == "ACTIVE"
    assert m_f.contract_state(distribution_f)["runs"] == {}
    env.set_time(T_END)
    ex_split = explain_contract_execution(distribution_f, observer=U_ALLY, rule_id="r_split")
    assert ex_split["execution"]["execution_state"] == "condition_false"
    assert ex_split["actual"]["state"] == "not_attempted"
    assert ex_split["claims"]["can_claim_money_arrived"] is False
    public_text_f = m_f.public_text()
    assert PUBLIC_FAILURE_TEXT in public_text_f and PUBLIC_NOT_DELIVERED_TEXT in public_text_f
    assert PUBLIC_DELIVERED_TEXT not in public_text_f




# ===========================================================================
# 12. Dedicated public/private/explanation boundary over a financed play
# ===========================================================================


def test_public_private_and_party_boundaries_on_financed_play(env):
    data = _financed_success_play(env, mode="entrusted")
    m = data["market"]
    closing, delivery, repayment = data["closing"], data["delivery"], data["repayment"]
    env.set_time(T_END)
    before = state_fingerprint()

    # Public feed: only public facts.  No private offers, exposure, clue, fee,
    # repayment amount, financing share or account balance.
    public_text = m.public_text()
    assert m.tender_text in public_text
    assert "85000" in public_text  # Vector's public bid
    assert PUBLIC_ONLINE_TEXT in public_text
    assert PUBLIC_DELIVERED_TEXT in public_text
    for needle in (
        "60000", "55000", "90000", "30000", "35000", "120000", "150000",
        BANK_EXPOSURE_MARKER, CLUE_MARKER, INFO_FEE_MARKER, REPAY_MARKER,
        "Atlas 出价", "old exposure", "旧项目",
    ):
        assert needle not in public_text, f"public feed leaked {needle!r}"

    # Inbox isolation: each role sees only its own brief, public broadcasts and
    # messages actually delivered to it.
    inboxes = {role: m.inbox_text(role) for role in NEWS_ROLES}
    assert "Atlas 出价 90000" in inboxes[U_HOLDER]
    assert "Atlas 出价 90000" not in inboxes[U_VECTOR]
    assert "Atlas 出价 90000" not in inboxes[U_BANK]
    assert "Atlas 出价 90000" not in inboxes[U_ATLAS]
    assert BANK_EXPOSURE_MARKER in inboxes[U_BANK]
    for role in (U_ATLAS, U_VECTOR, U_HOLDER, U_ORACLE, U_RETAIL, U_ALLY):
        assert BANK_EXPOSURE_MARKER not in inboxes[role]
    assert CLUE_MARKER in inboxes[U_ORACLE]
    for role in (U_ATLAS, U_VECTOR, U_BANK, U_HOLDER, U_RETAIL, U_ALLY):
        assert CLUE_MARKER not in inboxes[role]
    assert "35000" not in inboxes[U_HOLDER]
    assert "35000" not in inboxes[U_VECTOR]
    assert "120000" not in inboxes[U_ATLAS]
    assert "60000" not in inboxes[U_BANK]

    # Explanation authorisation:
    # - parties may read the contracts they are party to;
    # - non-parties and the public get generic denial/redaction, identical to a
    #   missing target and free of terms/amounts/memo;
    # - a party cannot read another account's period or raw availability.
    for cid in (closing, delivery, repayment):
        missing = explain_contract(str(uuid4()), observer=U_VECTOR)
        denied = explain_contract(cid, observer=U_VECTOR)
        assert denied["status"] == "denied" and denied == missing
        blob = json.dumps(denied, ensure_ascii=False)
        for secret in ("window purchase", "client delivery", "loan repayment", "Atlas", "90000", "60000"):
            assert secret not in blob
        public_contract = explain_contract(cid, observer="public", audience="public")
        assert public_contract["status"] == "redacted"
        assert str(cid) not in json.dumps(public_contract, ensure_ascii=False)
    assert explain_contract(closing, observer=U_ATLAS)["status"] == "ok"
    assert explain_contract(closing, observer=U_BANK)["status"] == "ok"
    assert explain_contract(closing, observer=U_HOLDER)["status"] == "ok"
    assert explain_contract(delivery, observer=U_BANK)["status"] == "denied"
    assert explain_contract(repayment, observer=U_HOLDER)["status"] == "denied"
    assert explain_contract(repayment, observer=U_ATLAS)["status"] == "ok"
    assert explain_contract(repayment, observer=U_BANK)["status"] == "ok"

    ex_atlas = explain_contract_execution(closing, observer=U_ATLAS, rule_id="r_close")
    ex_bank = explain_contract_execution(closing, observer=U_BANK, rule_id="r_close")
    ex_holder = explain_contract_execution(closing, observer=U_HOLDER, rule_id="r_close")
    # Each party sees its own availability and only actual aggregate flows;
    # every other party's raw availability and reason is redacted.
    assert _availability(ex_atlas)[(ATLAS, "CASH")]["available"] == pytest.approx(60000.0)
    assert _availability(ex_atlas)[(BANK, "CASH")]["available"] is None
    assert _availability(ex_atlas)[(HOLDER, "RIGHT")]["available"] is None
    assert _availability(ex_bank)[(BANK, "CASH")]["available"] == pytest.approx(120000.0)
    assert _availability(ex_bank)[(ATLAS, "CASH")]["available"] is None
    assert _availability(ex_bank)[(HOLDER, "RIGHT")]["available"] is None
    assert _availability(ex_holder)[(HOLDER, "RIGHT")]["available"] == pytest.approx(1.0)
    assert _availability(ex_holder)[(ATLAS, "CASH")]["available"] is None
    assert _availability(ex_holder)[(BANK, "CASH")]["available"] is None
    for ex in (ex_atlas, ex_bank, ex_holder):
        assert ex["actual"]["cash_total"] == pytest.approx(90000.0)
        assert ex["claims"]["can_claim_money_arrived"] is True
        assert ex["claims"]["can_claim_rights_transferred"] is True
        assert ex["claims"]["can_claim_right_used"] is False
        blob = json.dumps({k: v for k, v in ex.items() if k != "recorded_claims"}, ensure_ascii=False)
        for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "old exposure", "旧项目"):
            assert needle not in blob

    # Account periods: owner/controller only; unrelated party and other parties
    # get the same generic denial as a nonexistent account.
    assert explain_account_period(ATLAS, observer=U_ATLAS, from_at=T0, to_at=T_END)["status"] == "ok"
    assert explain_account_period(BANK, observer=U_BANK, from_at=T0, to_at=T_END)["status"] == "ok"
    for observer in (U_VECTOR, U_BANK, U_HOLDER):
        denied = explain_account_period(ATLAS, observer=observer, from_at=T0, to_at=T_END)
        missing = explain_account_period("project:nobody", observer=observer, from_at=T0, to_at=T_END)
        assert denied["status"] == "denied" and denied == missing
    assert explain_account_period(U_ORACLE, observer=U_ATLAS)["status"] == "denied"
    assert explain_account_period(U_ORACLE, observer=U_ORACLE)["status"] == "ok"

    # Explanations do not leak the private clue/exposure into any observer view.
    oracle_period = explain_account_period(U_ORACLE, observer=U_ORACLE, from_at=T0, to_at=T_END)
    bank_period = explain_account_period(BANK, observer=U_BANK, from_at=T0, to_at=T_END)
    assert CLUE_MARKER not in json.dumps(oracle_period, ensure_ascii=False)
    assert BANK_EXPOSURE_MARKER not in json.dumps(bank_period, ensure_ascii=False)

    # Public history / role review are blue-gold-bound; no compute leak and no
    # fabricated review.
    public_history = explain_public_history(as_of=T_END)
    assert public_history["status"] == "ok" and public_history["entries"] == []
    assert explain_role_review("bank", observer=U_BANK, as_of=T_END)["status"] == "no_scenario"
    assert explain_role_review("bank", observer=U_ATLAS, as_of=T_END)["status"] == "denied"

    # All explanation queries were read-only.
    assert state_fingerprint() == before
