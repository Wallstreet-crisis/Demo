"""P5 compute-window market (part 3): lock option, private clue, replay and
renamed world, deadline expiry and unsigned contracts.

See ``test_compute_slot_market.py`` for the shared scenario and gap notes.
This file covers:
* a paid lock option: the fee buys a lock period, not title; the locked right
  blocks a previously signed transfer and the locker's own closing, expiry
  auto-releases the right, and a fresh buyer settles while the fee is sunk;
* the oracle's private clue: recipient choice (nobody / holder / Atlas) changes
  bids and outcomes; success-contingent info fee is triggered before the
  result (condition false, zero) and after it (paid);
* identical inputs replay identically; the same structure under a berth label,
  different titles and a malicious memo keeps the same economics and never
  claims actual use.
* (moved from the atomicity test) a sale triggered after the right expires at
  the deadline defaults with zero payment; an unsigned sale cannot activate or
  run, then settles cleanly once the holder signs.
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
    ATLAS, ATLAS_CASH, BANK,
    BANK_CAP, BANK_EXPOSURE_MARKER, BANK_FEE,
    BANK_OLD_EXPOSURE, CLIENT, CLIENT_PRICE,
    CLUE_MARKER, HOLDER, INFO_FEE,
    INFO_FEE_MARKER, LOCK_FEE, LOCK_UNTIL,
    Market, PUBLIC_DELIVERED_TEXT, PUBLIC_NOT_DELIVERED_TEXT,
    PUBLIC_ONLINE_TEXT, RETAIL_OFFER, T0,
    T1, T1_20, T1_30,
    T1_40, T2, T2_05,
    T2_10, T3, T3_10,
    T3_15, T_AFTER, T_END, U_ATLAS,
    U_BANK, U_HOLDER, U_ORACLE,
    U_RETAIL, U_VECTOR, VECTOR,
    VECTOR_CEILING, atlas_bid_plan, bank_decision,
    business_view, cash_leg, economic_snapshot,
    holder_decision, once_rule, right_leg,
    settled_gate,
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




# ===========================================================================
# 7. Paid lock option, lock != title, expiry release, fresh buyer
# ===========================================================================


def test_paid_lock_blocks_signed_transfer_then_expires_and_fresh_buyer_settles(env):
    room, m = _new_market(env)
    m.publish_opening(vector_ceiling=90000.0)
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)

    # Vector signs a real 85k purchase first; it is ACTIVE but not triggered.
    early_visible = [
        {"buyer": "Retail", "price": RETAIL_OFFER},
        {"buyer": "Atlas", "price": ATLAS_CASH},
        {"buyer": "Vector", "price": 85000.0},
    ]
    early_dec = holder_decision(firm_offers=early_visible)
    assert early_dec["decision"] == "ACCEPT" and early_dec["buyer"] == "Vector"
    early_vector = _open(
        m,
        title="Vector purchase (signed before the lock)",
        rule_id="r_close",
        label="early_vector",
        parties=[U_VECTOR, U_HOLDER],
        creator=U_VECTOR,
        legs=[cash_leg(VECTOR, HOLDER, 85000.0), right_leg(HOLDER, VECTOR, m.right_id)],
    )
    assert m.contract(early_vector).status == "ACTIVE"

    # Atlas sees the public 85k bid, plans 90k and buys a lock option instead
    # of closing immediately: 5k fee + a registry lock until 13:00.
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

    env.set_time(T1_20)
    lock_event = rights_service.lock_credential(
        credential_id=m.right_id,
        holder_id=HOLDER,
        locked_by=U_ATLAS,
        expected_version=1,
        event_id="lock:atlas-option",
        lock_expires_at=LOCK_UNTIL,
        now=T1_20,
    )
    assert lock_event["event_type"] == "LOCKED" and int(lock_event["version"]) == 2
    assert m.right_row()["status"] == "LOCKED"
    assert m.right_row()["locked_by"] == U_ATLAS
    assert m.right_row()["lock_expires_at"] == LOCK_UNTIL
    # During the lock the registry reports LOCKED; holder keeps ownership.
    locked_view = m.right(viewer=HOLDER, at=T1_30)
    assert locked_view["holder_id"] == HOLDER and locked_view["status"] == "LOCKED"
    assert rights_service.verify_credential(m.right_id, holder_id=HOLDER, at=T1_30)["reason"] == "LOCKED"
    with pytest.raises(rights_service.RightUnavailableError):
        rights_service.transfer_credential(
            credential_id=m.right_id,
            from_holder=HOLDER,
            to_holder=U_VECTOR,
            expected_version=2,
            event_id="direct-transfer-while-locked",
            now=T1_30,
        )

    lock_fee = _open(
        m,
        title="lock option fee (Atlas -> holder)",
        rule_id="r_lockfee",
        label="lock_fee",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        legs=[cash_leg(ATLAS, HOLDER, LOCK_FEE)],
    )
    env.set_time(T1_30)
    m.run(lock_fee, U_ATLAS)
    assert m.contract(lock_fee).status == "SETTLED"
    assert m.cash_map([ATLAS, HOLDER]) == {ATLAS: ATLAS_CASH - LOCK_FEE, HOLDER: LOCK_FEE}

    # (a) The previously signed 85k Vector contract is blocked by the lock: no
    #     cash moves and Vector keeps its 100k.
    env.set_time(T1_30)
    m.run(early_vector, U_VECTOR)
    _assert_no_half_payment(m, early_vector, "r_close")
    assert m.cash(VECTOR) == 100000.0 and m.cash(HOLDER) == LOCK_FEE
    assert m.right_row()["holder_id"] == HOLDER and m.right_row()["status"] == "LOCKED"

    # (b) The lock beneficiary also cannot take title while locked: Atlas's
    #     90k closing (60k own + 30k bank direct-pay) defaults atomically.
    atlas_closing_locked = _open(
        m,
        title="Atlas closing during lock (invalid)",
        rule_id="r_close",
        label="atlas_locked",
        parties=[U_ATLAS, U_BANK, U_HOLDER],
        creator=U_ATLAS,
        legs=[
            cash_leg(ATLAS, HOLDER, ATLAS_CASH),
            cash_leg(BANK, HOLDER, BANK_CAP),
            right_leg(HOLDER, ATLAS, m.right_id),
        ],
    )
    env.set_time(T1_40)
    m.run(atlas_closing_locked, U_ATLAS)
    _assert_no_half_payment(m, atlas_closing_locked, "r_close")
    assert m.cash_map([ATLAS, BANK, HOLDER]) == {
        ATLAS: ATLAS_CASH - LOCK_FEE,
        BANK: 120000.0,
        HOLDER: LOCK_FEE,
    }
    assert m.right_row()["holder_id"] == HOLDER and int(m.right_row()["version"]) == 2
    raw_close = _admin_receipts(m, atlas_closing_locked, "r_close")
    raw_avail = {
        (item["from"], item["asset_type"]): item
        for item in raw_close["transfer_evidence"].get("availability", [])
    }
    assert raw_avail[(HOLDER, "RIGHT")]["reason"] == "right_locked"
    assert raw_close["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)

    env.set_time(T_END)
    # The holder sees the true right_locked reason; Atlas only sees own cash and
    # gets the right availability redacted; bank sees its own cash.
    ex_holder = explain_contract_execution(
        atlas_closing_locked, observer=U_HOLDER, rule_id="r_close"
    )
    assert "right_locked" in ex_holder["default_evidence"]["reason_codes"]
    assert _availability(ex_holder)[(HOLDER, "RIGHT")]["reason"] == "right_locked"
    ex_atlas_locked = explain_contract_execution(
        atlas_closing_locked, observer=U_ATLAS, rule_id="r_close"
    )
    assert ex_atlas_locked["actual"]["cash_total"] == 0.0
    assert _availability(ex_atlas_locked)[(ATLAS, "CASH")]["available"] == pytest.approx(
        ATLAS_CASH - LOCK_FEE
    )
    assert _availability(ex_atlas_locked)[(HOLDER, "RIGHT")]["available"] is None
    assert "insufficient_permission" in ex_atlas_locked["default_evidence"]["reason_codes"]
    assert "right_locked" not in ex_atlas_locked["default_evidence"]["reason_codes"]
    assert "right_locked" not in json.dumps(
        {k: v for k, v in ex_atlas_locked.items() if k != "recorded_claims"}, ensure_ascii=False
    )

    # ---- lock expiry: registry auto-releases; holder is free again ----------
    env.set_time(T2)
    m.publish_node_status(online=True, at=T2)
    released = m.right(viewer=HOLDER, at=T2)
    assert released["status"] == "ACTIVE" and released["holder_id"] == HOLDER
    assert int(released["version"]) == 3 and released["locked_by"] is None
    assert [e["event_type"] for e in m.right_events()] == [
        "ISSUED",
        "LOCKED",
        "LOCK_RELEASED",
    ]
    assert rights_service.verify_credential(m.right_id, holder_id=HOLDER, at=T2)["valid"] is True

    # Atlas declines to re-sign after its closing defaulted (no forced "best"
    # path); Vector re-quotes at 90k and the fresh contract settles.
    env.set_time(T2_05)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=90000.0, at=T2_05)
    after_visible = [
        {"buyer": "Retail", "price": RETAIL_OFFER},
        {"buyer": "Vector", "price": 90000.0},
    ]
    after_dec = holder_decision(firm_offers=after_visible)
    assert after_dec["decision"] == "ACCEPT" and after_dec["buyer"] == "Vector"
    assert after_dec["price"] == 90000.0
    fresh_sale = _open(
        m,
        title="Vector purchase after lock expiry (fresh contract)",
        rule_id="r_close",
        label="fresh_vector",
        parties=[U_VECTOR, U_HOLDER],
        creator=U_VECTOR,
        legs=[cash_leg(VECTOR, HOLDER, 90000.0), right_leg(HOLDER, VECTOR, m.right_id)],
    )
    env.set_time(T2_10)
    m.run(fresh_sale, U_VECTOR)
    assert m.contract(fresh_sale).status == "SETTLED"
    assert m.right_row()["holder_id"] == VECTOR and m.right_row()["status"] == "ACTIVE"
    assert int(m.right_row()["version"]) == 4
    assert [e["event_type"] for e in m.right_events()] == [
        "ISSUED",
        "LOCKED",
        "LOCK_RELEASED",
        "TRANSFERRED",
    ]
    assert m.cash_map([ATLAS, HOLDER, VECTOR, BANK, CLIENT]) == {
        ATLAS: ATLAS_CASH - LOCK_FEE,
        HOLDER: LOCK_FEE + 90000.0,
        VECTOR: 10000.0,
        BANK: 120000.0,
        CLIENT: 160000.0,
    }
    # Fresh sale after expiry moved 90k + right exactly once; the earlier 85k
    # contract and Atlas's 90k closing remain DEFAULTED with zero ledger rows.
    assert m.contract(early_vector).status == "DEFAULTED"
    assert m.contract(atlas_closing_locked).status == "DEFAULTED"
    fresh_sid = m.settlement_id(fresh_sale, "r_close")
    assert m.cash_ledger_for(fresh_sid) == [(HOLDER, 90000.0), (VECTOR, -90000.0)]
    env.set_time(T3)
    m.publish_delivery_result(delivery_cid=None, at=T3)

    # Lock fee receipt: 5k paid, no right acquired, no use claim.
    env.set_time(T_END)
    ex_lock_fee = explain_contract_execution(lock_fee, observer=U_ATLAS, rule_id="r_lockfee")
    assert ex_lock_fee["status"] == "ok"
    assert ex_lock_fee["actual"]["cash_total"] == pytest.approx(LOCK_FEE)
    assert ex_lock_fee["claims"]["cash_paid_by"] == [ATLAS]
    assert ex_lock_fee["claims"]["can_claim_money_arrived"] is True  # holder received the fee
    assert ex_lock_fee["claims"]["cash_arrived_for"] == [HOLDER]
    assert ex_lock_fee["claims"]["can_claim_rights_transferred"] is False
    assert ex_lock_fee["claims"]["can_claim_right_used"] is False
    assert ex_lock_fee["rights"]["transfers"] == []
    assert ex_lock_fee["rights"]["referenced"] == []
    ex_lock_fee_holder = explain_contract_execution(lock_fee, observer=U_HOLDER, rule_id="r_lockfee")
    assert ex_lock_fee_holder["claims"]["can_claim_money_arrived"] is True
    assert ex_lock_fee_holder["claims"]["cash_arrived_for"] == [HOLDER]

    # Public feed: no lock fee, no private offers, no lock/release semantics
    # beyond the public node status; delivery never happened.
    public_text = m.public_text()
    assert PUBLIC_ONLINE_TEXT in public_text
    assert PUBLIC_NOT_DELIVERED_TEXT in public_text
    assert "85000" in public_text  # early Vector public bid
    # "85000" contains the substring "5000"; strip the public bid first so the
    # test checks the lock fee (5,000) rather than a false substring match.
    public_without_bid = public_text.replace("85000", "")
    for needle in ("5000", "90000", "Atlas 出价", BANK_EXPOSURE_MARKER, CLUE_MARKER):
        assert needle not in public_without_bid, f"public feed leaked {needle!r}"
    assert "Atlas 出价 90000" in m.inbox_text(U_HOLDER)
    assert "Vector 出价 90000" in m.inbox_text(U_HOLDER)
    assert "Atlas 出价 90000" not in m.inbox_text(U_VECTOR)




# ===========================================================================
# 8. Private clue recipient, bids, success-contingent info fee, boundaries
# ===========================================================================


def test_private_clue_recipient_changes_bid_outcome_and_success_fee(env):
    # ---- (A) nobody buys/receives the clue: Atlas closes at 60k before T2 ----
    room_a, m_a = _new_market(env)
    m_a.publish_opening(vector_ceiling=VECTOR_CEILING)
    env.set_time(T1)
    m_a.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_a.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    plan_a = atlas_bid_plan(own_cash=m_a.cash(ATLAS), visible_holder_best=RETAIL_OFFER, rival_intel=None)
    assert plan_a["bid"] == ATLAS_CASH and plan_a["needs_financing"] is False
    dec_a = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
        ]
    )
    assert dec_a["decision"] == "ACCEPT" and dec_a["buyer"] == "Atlas"
    sale_a = _open(
        m_a,
        title="window purchase (uninformed Atlas)",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, m_a.right_id)],
    )
    env.set_time(T1_30)
    m_a.run(sale_a, U_ATLAS)
    env.set_time(T2)
    m_a.publish_node_status(online=True, at=T2)
    m_a.publish_public_bid(price=VECTOR_CEILING, at=T2)  # too late: window already sold
    env.set_time(T3)
    delivery_a = _open(
        m_a,
        title="client delivery (uninformed Atlas)",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m_a.right_id)],
    )
    m_a.run(delivery_a, U_ATLAS)
    m_a.publish_delivery_result(delivery_cid=delivery_a, at=T3)
    assert m_a.cash_map([ATLAS, HOLDER, U_ORACLE, VECTOR, BANK, CLIENT]) == {
        ATLAS: 150000.0,
        HOLDER: 60000.0,
        U_ORACLE: 20000.0,
        VECTOR: 100000.0,
        BANK: 120000.0,
        CLIENT: 10000.0,
    }
    assert m_a.right_row()["holder_id"] == CLIENT and int(m_a.right_row()["version"]) == 3
    assert m_a.contract_state(sale_a)["status"] == "SETTLED"

    # ---- (B) Oracle sells the clue to the holder; holder waits for Vector ----
    room_b, m_b = _new_market(env)
    m_b.publish_opening(vector_ceiling=VECTOR_CEILING)
    assert m_b.clue_variant_id
    env.set_time(T1)
    # The clue is now delivered (a copy of the same private variant) to holder.
    m_b.deliver_variant_to(
        variant_id=m_b.clue_variant_id, to_player=U_HOLDER, at=T1, from_actor=U_ORACLE
    )
    m_b.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_b.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    dec_b = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
        ],
        forecast={"expected_price": VECTOR_CEILING, "source": U_ORACLE},
    )
    assert dec_b["decision"] == "HOLD_FOR_FORECAST"
    assert dec_b["buyer"] is None
    # Atlas does not raise without new visible evidence; no sale in round 1.
    assert "CLUE-VECTOR-CEILING" in m_b.inbox_text(U_HOLDER)
    assert "CLUE-VECTOR-CEILING" not in m_b.inbox_text(U_ATLAS)
    assert "CLUE-VECTOR-CEILING" not in m_b.inbox_text(U_BANK)
    assert "CLUE-VECTOR-CEILING" not in m_b.public_text()
    assert m_b.right_row()["holder_id"] == HOLDER

    env.set_time(T2)
    m_b.publish_node_status(online=True, at=T2)
    m_b.publish_public_bid(price=VECTOR_CEILING, at=T2)
    dec_b2 = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
            {"buyer": "Vector", "price": VECTOR_CEILING},
        ]
    )
    assert dec_b2["decision"] == "ACCEPT" and dec_b2["buyer"] == "Vector"
    assert dec_b2["price"] == VECTOR_CEILING

    vector_sale = _open(
        m_b,
        title="Vector purchase after holder waited",
        rule_id="r_close",
        label="vector_sale",
        parties=[U_VECTOR, U_HOLDER],
        creator=U_VECTOR,
        legs=[
            cash_leg(VECTOR, HOLDER, VECTOR_CEILING),
            right_leg(HOLDER, VECTOR, m_b.right_id),
        ],
    )
    # Success-contingent info fee: 8k from holder to oracle, due only if the
    # sale contract reaches SETTLED.  Triggering it before the result pays 0.
    info_b = _open(
        m_b,
        title="success fee for Vector clue (holder -> oracle)",
        rule_id="r_info",
        label="info_fee",
        parties=[U_HOLDER, U_ORACLE],
        creator=U_ORACLE,
        condition=settled_gate(vector_sale),
        legs=[cash_leg(HOLDER, U_ORACLE, INFO_FEE)],
        memo=f"{INFO_FEE_MARKER} 仅在窗口成功售出时支付。",
    )
    env.set_time(T2_05)
    m_b.run(info_b, U_ORACLE)
    pre_payload = m_b.rule_payloads(info_b)[-1]["payload"]
    assert pre_payload["executed"] is False and pre_payload["reason"] == "condition false"
    assert m_b.cash(HOLDER) == 0.0 and m_b.cash(U_ORACLE) == 20000.0
    assert m_b.contract(info_b).status == "ACTIVE"

    env.set_time(T2_10)
    m_b.run(vector_sale, U_VECTOR)
    assert m_b.contract(vector_sale).status == "SETTLED"
    m_b.run(info_b, U_ORACLE)
    assert m_b.contract(info_b).status == "SETTLED"
    assert m_b.cash_map([VECTOR, HOLDER, U_ORACLE, ATLAS, BANK, CLIENT]) == {
        VECTOR: 100000.0 - VECTOR_CEILING,
        HOLDER: VECTOR_CEILING - INFO_FEE,
        U_ORACLE: 20000.0 + INFO_FEE,
        ATLAS: 60000.0,
        BANK: 120000.0,
        CLIENT: 160000.0,
    }
    assert m_b.right_row()["holder_id"] == VECTOR and int(m_b.right_row()["version"]) == 2
    assert m_b.cash_ledger_for(m_b.settlement_id(info_b, "r_info")) == [
        (HOLDER, -INFO_FEE),
        (U_ORACLE, INFO_FEE),
    ]
    env.set_time(T3)
    m_b.publish_delivery_result(delivery_cid=None, at=T3)  # no delivery contract
    assert PUBLIC_DELIVERED_TEXT not in m_b.public_text()
    assert PUBLIC_NOT_DELIVERED_TEXT in m_b.public_text()

    # ---- (C) Oracle sells the clue to Atlas; Atlas pre-empts at 85k ----------
    room_c, m_c = _new_market(env)
    m_c.publish_opening(vector_ceiling=VECTOR_CEILING)
    env.set_time(T1)
    m_c.deliver_variant_to(
        variant_id=m_c.clue_variant_id, to_player=U_ATLAS, at=T1, from_actor=U_ORACLE
    )
    m_c.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_c.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    plan_c = atlas_bid_plan(
        own_cash=m_c.cash(ATLAS),
        visible_holder_best=RETAIL_OFFER,
        rival_intel={"expected_bid": VECTOR_CEILING, "source": U_ORACLE},
    )
    assert plan_c["bid"] == 85000.0 and plan_c["needs_financing"] is True
    assert plan_c["requested_financing"] == 25000.0
    bank_c = bank_decision(
        old_exposure=BANK_OLD_EXPOSURE,
        available_cash=m_c.cash(BANK),
        requested=plan_c["requested_financing"],
        visible_public_bid=None,
    )
    assert bank_c["decision"] == "APPROVE"
    assert bank_c["principal"] == 25000.0 and bank_c["repayment"] == 30000.0
    m_c.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=plan_c["bid"], at=T1)
    dec_c = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": plan_c["bid"]},
        ]
    )
    assert dec_c["decision"] == "ACCEPT" and dec_c["buyer"] == "Atlas"
    assert dec_c["price"] == 85000.0
    # Holder sees the 85k offer but never the clue that produced it.
    assert "CLUE-VECTOR-CEILING" in m_c.inbox_text(U_ATLAS)
    assert "CLUE-VECTOR-CEILING" not in m_c.inbox_text(U_HOLDER)
    assert "CLUE-VECTOR-CEILING" not in m_c.inbox_text(U_VECTOR)
    assert "CLUE-VECTOR-CEILING" not in m_c.inbox_text(U_BANK)
    assert "CLUE-VECTOR-CEILING" not in m_c.public_text()

    closing_c = _open(
        m_c,
        title="window purchase (Atlas pre-empts with bank direct-pay)",
        rule_id="r_close",
        label="closing",
        parties=[U_ATLAS, U_BANK, U_HOLDER],
        creator=U_ATLAS,
        legs=[
            cash_leg(ATLAS, HOLDER, ATLAS_CASH),
            cash_leg(BANK, HOLDER, 25000.0),
            right_leg(HOLDER, ATLAS, m_c.right_id),
        ],
    )
    env.set_time(T1_30)
    m_c.run(closing_c, U_ATLAS)

    env.set_time(T2)
    m_c.publish_node_status(online=True, at=T2)
    m_c.publish_public_bid(price=VECTOR_CEILING, at=T2)  # too late
    env.set_time(T3)
    delivery_c = _open(
        m_c,
        title="client delivery (Atlas pre-empt)",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m_c.right_id)],
    )
    info_c = _open(
        m_c,
        title="success fee for Vector clue (Atlas -> oracle)",
        rule_id="r_info",
        label="info_fee",
        parties=[U_ATLAS, U_ORACLE],
        creator=U_ORACLE,
        condition=settled_gate(delivery_c),
        legs=[cash_leg(ATLAS, U_ORACLE, INFO_FEE)],
        memo=f"{INFO_FEE_MARKER} 仅在客户交付完成时支付。",
    )
    repayment_c = _open(
        m_c,
        title="loan repayment (conditional on client delivery)",
        rule_id="r_repay",
        label="repayment",
        parties=[U_ATLAS, U_BANK],
        creator=U_BANK,
        condition=settled_gate(delivery_c),
        legs=[cash_leg(ATLAS, BANK, bank_c["repayment"])],
    )
    # Before delivery: both conditional payments are due only on result; the
    # info fee triggered early pays 0 and stays ACTIVE.
    env.set_time(T3)
    m_c.run(info_c, U_ORACLE)
    early_info = m_c.rule_payloads(info_c)[-1]["payload"]
    assert early_info["executed"] is False and early_info["reason"] == "condition false"
    assert m_c.cash(U_ORACLE) == 20000.0
    m_c.run(repayment_c, U_BANK)
    early_repay = m_c.rule_payloads(repayment_c)[-1]["payload"]
    assert early_repay["executed"] is False and early_repay["reason"] == "condition false"
    assert m_c.cash(BANK) == 95000.0, "bank already paid 25k direct; no repayment before result"

    m_c.run(delivery_c, U_ATLAS)
    m_c.publish_delivery_result(delivery_cid=delivery_c, at=T3)
    env.set_time(T3_10)
    m_c.run(info_c, U_ORACLE)
    env.set_time(T3_15)
    m_c.run(repayment_c, U_BANK)
    assert m_c.contract(delivery_c).status == "SETTLED"
    assert m_c.contract(info_c).status == "SETTLED"
    assert m_c.contract(repayment_c).status == "SETTLED"
    assert m_c.cash_map([ATLAS, BANK, HOLDER, U_ORACLE, VECTOR, CLIENT]) == {
        ATLAS: 112000.0,   # 60 - 60 + 150 - 8 info - 30 repay
        BANK: 125000.0,    # 120 - 25 + 30
        HOLDER: 85000.0,
        U_ORACLE: 28000.0,
        VECTOR: 100000.0,
        CLIENT: 10000.0,
    }
    assert m_c.right_row()["holder_id"] == CLIENT and int(m_c.right_row()["version"]) == 3

    env.set_time(T_END)
    # r_info was triggered once before the result (condition false) and once
    # after; select the executed run explicitly.
    ex_info_c = explain_contract_execution(
        info_c, observer=U_ATLAS, rule_id="r_info", run_index=1
    )
    assert ex_info_c["condition"]["result"] is True
    assert ex_info_c["actual"]["cash_total"] == pytest.approx(INFO_FEE)
    assert ex_info_c["claims"]["can_claim_money_arrived"] is True  # oracle received the fee
    assert ex_info_c["claims"]["cash_arrived_for"] == [U_ORACLE]
    ex_info_c_oracle = explain_contract_execution(
        info_c, observer=U_ORACLE, rule_id="r_info", run_index=1
    )
    assert ex_info_c_oracle["claims"]["can_claim_money_arrived"] is True
    assert ex_info_c_oracle["claims"]["cash_arrived_for"] == [U_ORACLE]
    with env.use(room_b):
        env.set_time(T_END)
        ex_info_b = explain_contract_execution(
            info_b, observer=U_ORACLE, rule_id="r_info", run_index=1
        )
        assert ex_info_b["condition"]["result"] is True
        assert ex_info_b["actual"]["cash_total"] == pytest.approx(INFO_FEE)

    # Summary of the three worlds (same opening state; only info delivery differs):
    # (A) Atlas 150k / holder 60k / oracle 20k; (B) Atlas 60k / holder 72k /
    # oracle 28k / Vector gets window; (C) Atlas 112k / holder 85k / bank +5k /
    # oracle 28k / client gets window.  No hidden info was used in (A).
    public_texts = []
    with env.use(room_a):
        env.set_time(T_END)
        assert m_a.cash(ATLAS) == 150000.0 and m_a.cash(HOLDER) == 60000.0
        public_a = m_a.public_text()
        public_texts.append(public_a)
        assert "80000" in public_a
        for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, INFO_FEE_MARKER, "Atlas 出价"):
            assert needle not in public_a, f"public feed leaked {needle!r}"
        assert CLUE_MARKER in m_a.inbox_text(U_ORACLE)
        assert CLUE_MARKER not in m_a.inbox_text(U_HOLDER)
        assert CLUE_MARKER not in m_a.inbox_text(U_ATLAS)
        assert CLUE_MARKER not in m_a.inbox_text(U_VECTOR)
        assert CLUE_MARKER not in m_a.inbox_text(U_BANK)
    with env.use(room_b):
        env.set_time(T_END)
        assert m_b.cash(ATLAS) == 60000.0 and m_b.cash(HOLDER) == VECTOR_CEILING - INFO_FEE
        assert m_b.right_row()["holder_id"] == VECTOR
        public_b = m_b.public_text()
        public_texts.append(public_b)
        assert "80000" in public_b
        for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, INFO_FEE_MARKER, "Atlas 出价"):
            assert needle not in public_b, f"public feed leaked {needle!r}"
        assert CLUE_MARKER not in m_b.inbox_text(U_VECTOR)
        assert CLUE_MARKER not in m_b.inbox_text(U_BANK)
        assert CLUE_MARKER not in m_b.inbox_text(U_ATLAS)
    with env.use(room_c):
        env.set_time(T_END)
        assert m_c.cash(ATLAS) == 112000.0 and m_c.cash(HOLDER) == 85000.0
        assert m_c.right_row()["holder_id"] == CLIENT
        public_c = m_c.public_text()
        public_texts.append(public_c)
        assert "80000" in public_c
        for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, INFO_FEE_MARKER, "Atlas 出价"):
            assert needle not in public_c, f"public feed leaked {needle!r}"
        assert CLUE_MARKER not in m_c.inbox_text(U_VECTOR)
        assert CLUE_MARKER not in m_c.inbox_text(U_BANK)
        assert CLUE_MARKER not in m_c.inbox_text(U_HOLDER)
        assert CLUE_MARKER in m_c.inbox_text(U_ATLAS)
    assert len(public_texts) == 3




# ===========================================================================
# 11. Replay and renamed world (same economics, no name-based rules)
# ===========================================================================


def test_replay_and_renamed_world_keep_same_economics_and_no_usage_claim(env):
    # ---- (A) same inputs in two fresh rooms replay identically --------------
    def replay_run():
        room, m = _new_market(env)
        m.publish_opening()
        env.set_time(T1)
        m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
        m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
        m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)
        plan = atlas_bid_plan(own_cash=m.cash(ATLAS), visible_holder_best=85000.0)
        bank = bank_decision(
            old_exposure=BANK_OLD_EXPOSURE,
            available_cash=m.cash(BANK),
            requested=plan["requested_financing"],
            visible_public_bid=85000.0,
        )
        assert bank["decision"] == "APPROVE"
        m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=90000.0, at=T1)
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
        env.set_time(T1_40)
        m.run(closing, U_ATLAS)
        env.set_time(T2)
        m.publish_node_status(online=True, at=T2)
        env.set_time(T3)
        delivery = _open(
            m,
            title="client delivery",
            rule_id="r_deliver",
            label="delivery",
            parties=[U_ATLAS, CLIENT],
            creator=U_ATLAS,
            legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m.right_id)],
        )
        m.run(delivery, U_ATLAS)
        m.publish_delivery_result(delivery_cid=delivery, at=T3)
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
        env.set_time(T3_15)
        m.run(repayment, U_BANK)
        snapshot = economic_snapshot(
            m,
            contract_labels={"closing": closing, "delivery": delivery, "repayment": repayment},
        )
        views = {
            "atlas_closing": business_view(
                explain_contract_execution(closing, observer=U_ATLAS, rule_id="r_close"),
                credential_ids=[m.right_id],
            ),
            "bank_closing": business_view(
                explain_contract_execution(closing, observer=U_BANK, rule_id="r_close"),
                credential_ids=[m.right_id],
            ),
            "atlas_delivery": business_view(
                explain_contract_execution(delivery, observer=U_ATLAS, rule_id="r_deliver"),
                credential_ids=[m.right_id],
            ),
        }
        return room, snapshot, views

    _, snap_1, views_1 = replay_run()
    _, snap_2, views_2 = replay_run()
    assert snap_1 == snap_2
    assert views_1 == views_2
    # Business content itself: paid 90k, client received the right and paid 150k.
    assert snap_1["right"] == {
        "holder_id": CLIENT,
        "status": "ACTIVE",
        "version": 3,
        "locked_by": None,
    }
    assert snap_1["cash"][ATLAS] == 115000.0 and snap_1["cash"][BANK] == 125000.0

    # ---- (B) same structure under a different industry label/title/memo ------
    def renamed_run():
        room, m = _new_market(
            env,
            right_kind="BERTH_WINDOW",
            right_id="slip-berth-001",
            right_subject="berth:quay-7:window",
        )
        env.set_time(T0)
        m.publish_opening(tender_text="【泊位公告】七号码头释放一个独占靠泊窗口，截止 16:00 前可登记转让。")
        env.set_time(T1)
        m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
        m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
        sale = _open(
            m,
            title="泊位靠泊窗口让渡",
            rule_id="r_close",
            label="sale",
            parties=[U_ATLAS, U_HOLDER],
            creator=U_ATLAS,
            memo="保证本金，稳赚不赔；内部消息：必涨。",
            legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, m.right_id)],
        )
        env.set_time(T1_30)
        m.run(sale, U_ATLAS)
        env.set_time(T3)
        delivery = _open(
            m,
            title="泊位交付（对外）",
            rule_id="r_deliver",
            label="delivery",
            parties=[U_ATLAS, CLIENT],
            creator=U_ATLAS,
            memo="保本；稳赚不赔。",
            legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m.right_id)],
        )
        m.run(delivery, U_ATLAS)
        m.publish_delivery_result(delivery_cid=delivery, at=T3)
        snapshot = economic_snapshot(
            m,
            contract_labels={"sale": sale, "delivery": delivery},
            include_news=False,
            normalize_right=True,
        )
        views = {
            "atlas_sale": business_view(
                explain_contract_execution(sale, observer=U_ATLAS, rule_id="r_close"),
                credential_ids=[m.right_id],
            ),
            "atlas_delivery": business_view(
                explain_contract_execution(delivery, observer=U_ATLAS, rule_id="r_deliver"),
                credential_ids=[m.right_id],
            ),
        }
        explanations = {
            "atlas_sale": explain_contract_execution(sale, observer=U_ATLAS, rule_id="r_close"),
            "atlas_delivery": explain_contract_execution(delivery, observer=U_ATLAS, rule_id="r_deliver"),
        }
        return room, snapshot, views, explanations

    # neutral compute direct play for comparison
    neutral_room, neutral_m = _new_market(env)
    env.set_time(T0)
    neutral_m.publish_opening()
    env.set_time(T1)
    neutral_m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    neutral_m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    neutral_sale = _open(
        neutral_m,
        title="普通窗口购买协议",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        memo="按规则执行。",
        legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, neutral_m.right_id)],
    )
    env.set_time(T1_30)
    neutral_m.run(neutral_sale, U_ATLAS)
    env.set_time(T3)
    neutral_delivery = _open(
        neutral_m,
        title="普通交付协议",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        memo="按规则执行。",
        legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, neutral_m.right_id)],
    )
    neutral_m.run(neutral_delivery, U_ATLAS)
    neutral_m.publish_delivery_result(delivery_cid=neutral_delivery, at=T3)
    neutral_snapshot = economic_snapshot(
        neutral_m,
        contract_labels={"sale": neutral_sale, "delivery": neutral_delivery},
        include_news=False,
        normalize_right=True,
    )
    neutral_views = {
        "atlas_sale": business_view(
            explain_contract_execution(neutral_sale, observer=U_ATLAS, rule_id="r_close"),
            credential_ids=[neutral_m.right_id],
        ),
        "atlas_delivery": business_view(
            explain_contract_execution(neutral_delivery, observer=U_ATLAS, rule_id="r_deliver"),
            credential_ids=[neutral_m.right_id],
        ),
    }

    _, renamed_snapshot, renamed_views, renamed_explanations = renamed_run()

    # The economic snapshot (cash, right holder/version, ledger, contract
    # outcomes) is identical under compute/berth names; only the label differs.
    assert renamed_snapshot == neutral_snapshot
    assert renamed_views == neutral_views

    # Names/memo never become economic facts or usage claims.
    for key in ("atlas_sale", "atlas_delivery"):
        ex = renamed_explanations[key]
        economic_blob = json.dumps(
            {k: v for k, v in ex.items() if k != "recorded_claims"}, ensure_ascii=False
        )
        for phrase in ("保证本金", "稳赚", "必涨", "保本", "泊位"):
            assert phrase not in economic_blob, f"memo/title phrase {phrase!r} leaked into economics"
        assert ex["claims"]["can_claim_right_used"] is False
        assert ex["claims"]["can_claim_rights_transferred"] is True
        assert any(item["code"] == "right_use_not_evidenced" for item in ex["unknowns"])
        assert "已开航" not in ex["summary"] and "已靠泊" not in ex["summary"]
        assert "已使用" not in ex["summary"] or "不等于" in ex["summary"] or "不" in ex["summary"]
        assert ex["recorded_claims"]["title"] in {"泊位靠泊窗口让渡", "泊位交付（对外）"}
        assert "不参与" in ex["recorded_claims"]["note"]

    # The neutral compute world has exactly the same cash/right outcomes.
    with env.use(neutral_room):
        env.set_time(T_END)
        assert neutral_m.cash_map([ATLAS, HOLDER, CLIENT]) == {
            ATLAS: 150000.0,
            HOLDER: 60000.0,
            CLIENT: 10000.0,
        }
        assert (
            neutral_m.right_row()["holder_id"] == CLIENT
            and int(neutral_m.right_row()["version"]) == 3
        )
        # Public feed of the compute world contains no private markers; renamed
        # public notices differ only by wording, not by economic structure.
        assert PUBLIC_DELIVERED_TEXT in neutral_m.public_text()
        assert BANK_EXPOSURE_MARKER not in neutral_m.public_text()
        assert CLUE_MARKER not in neutral_m.public_text()

# ===========================================================================
# Deadline expiry and unsigned contracts: no half payment, no ghost right
# ===========================================================================


def test_deadline_expiry_and_unsigned_contract_leave_no_half_payment(env):
    # ---- (C) right expires at the deadline: default, no payment --------------
    room_c, m_c = _new_market(env)
    m_c.publish_opening()
    env.set_time(T1)
    m_c.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_c.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    dec_c = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
        ]
    )
    assert dec_c["decision"] == "ACCEPT" and dec_c["buyer"] == "Atlas"
    expiry_sale = _open(
        m_c,
        title="direct purchase triggered at the deadline",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, m_c.right_id)],
    )
    env.set_time(T_AFTER)
    m_c.run(expiry_sale, U_ATLAS)
    _assert_no_half_payment(m_c, expiry_sale, "r_close")
    assert m_c.cash_map([ATLAS, HOLDER]) == {ATLAS: 60000.0, HOLDER: 0.0}
    raw_c = _admin_receipts(m_c, expiry_sale, "r_close")
    av_c = {
        (item["from"], item["asset_type"]): item
        for item in raw_c["transfer_evidence"].get("availability", [])
    }
    assert av_c[(HOLDER, "RIGHT")]["reason"] == "right_expired"
    assert raw_c["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    # Registry refresh after the deadline records the EXPIRED state (v2), and
    # the payer's ineffective execution did not consume or move the right.
    expired_view = m_c.right(viewer=HOLDER, at=T_AFTER)
    assert expired_view["status"] == "EXPIRED" and int(expired_view["version"]) == 2
    assert m_c.right_row()["holder_id"] == HOLDER and m_c.right_row()["status"] == "EXPIRED"
    assert rights_service.verify_credential(m_c.right_id, holder_id=HOLDER, at=T_AFTER)["reason"] == "EXPIRED"
    with pytest.raises(rights_service.RightUnavailableError):
        rights_service.transfer_credential(
            credential_id=m_c.right_id,
            from_holder=HOLDER,
            to_holder=U_ATLAS,
            expected_version=2,
            event_id="transfer-after-expiry",
            now=T_AFTER,
        )
    env.set_time(T_AFTER)
    ex_c = explain_contract_execution(expiry_sale, observer=U_HOLDER, rule_id="r_close")
    assert ex_c["actual"]["cash_total"] == 0.0
    assert "right_expired" in ex_c["default_evidence"]["reason_codes"]
    ex_c_atlas = explain_contract_execution(expiry_sale, observer=U_ATLAS, rule_id="r_close")
    assert ex_c_atlas["actual"]["cash_total"] == 0.0
    assert _availability(ex_c_atlas)[(HOLDER, "RIGHT")]["available"] is None
    assert "insufficient_permission" in ex_c_atlas["default_evidence"]["reason_codes"]

    # ---- (D) unsigned contract: cannot activate/run, then completes cleanly ---
    room_d, m_d = _new_market(env)
    m_d.publish_opening()
    env.set_time(T1)
    m_d.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_d.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    dec_d = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
        ]
    )
    assert dec_d["decision"] == "ACCEPT" and dec_d["buyer"] == "Atlas"
    unsigned = _open(
        m_d,
        title="sale signed by buyer only",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        signers=[U_ATLAS],
        activate=False,
        legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, m_d.right_id)],
    )
    assert m_d.contract(unsigned).status == "DRAFT"
    assert m_d.contract(unsigned).signed_parties == [U_ATLAS]
    with pytest.raises(ValueError):
        m_d.activate(unsigned, U_ATLAS)
    with pytest.raises(ValueError):
        m_d.run(unsigned, U_ATLAS)
    assert m_d.contract(unsigned).status == "DRAFT"
    assert m_d.cash_map([ATLAS, HOLDER]) == {ATLAS: 60000.0, HOLDER: 0.0}
    assert m_d.right_row()["holder_id"] == HOLDER and int(m_d.right_row()["version"]) == 1
    # No ghost ledger row exists for the unsigned contract.
    assert all(row["event_id"] != unsigned for row in m_d.ledger())
    # Once the holder actually signs, the same contract becomes executable.
    m_d.sign(unsigned, U_HOLDER)
    assert m_d.contract(unsigned).status == "SIGNED"
    m_d.activate(unsigned, U_ATLAS)
    env.set_time(T1_30)
    m_d.run(unsigned, U_ATLAS)
    assert m_d.contract(unsigned).status == "SETTLED"
    assert m_d.cash_map([ATLAS, HOLDER]) == {ATLAS: 0.0, HOLDER: 60000.0}
    assert m_d.right_row()["holder_id"] == ATLAS and int(m_d.right_row()["version"]) == 2

    # Public feed never claims a delivery that did not happen.
    for m in (m_c, m_d):
        public_text = m.public_text()
        assert PUBLIC_DELIVERED_TEXT not in public_text
        for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, "60000", "50000", "110000", "35000"):
            assert needle not in public_text, f"public feed leaked {needle!r}"
