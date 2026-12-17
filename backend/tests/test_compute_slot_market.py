"""P5 compute-window market (part 1): direct purchase, visible competition,
early resale and contract-atomicity boundaries.

Second free-economy acceptance scenario (设计 15 §4), split across three test
files that share ``compute_slot_fixture.py``:

* ``test_compute_slot_market.py`` (this file): direct purchase + delivery +
  actual use, one visible competitor offer changing the holder's decision and
  Atlas's financing, early resale/assignment chain with stale seller, and
  insufficient funds / post-signature outflow leaving no half payment.
* (shared section 9) the bank's own visible old-project exposure changing its
  financing decision and Atlas's abandon-vs-finance choice.
* ``test_compute_slot_financing.py``: entrusted vs independent financing, node
  failure, joint bid + fixed-pool split, public/private/explanations boundary.
* ``test_compute_slot_info_control.py``: paid lock option and expiry recovery,
  private clue recipient and success-contingent info fee, replay and renamed
  world, and deadline-expiry / unsigned-contract atomicity.

All economic effects run through the real ``ContractService``, contract-rule
evaluator, SQLite ledger, ``rights`` registry and ``NewsService``.  No
product-specific rule, asset, action or module is added to production code.
Known gaps are stated in comments and in the delivery report: physical compute
execution is not a world capability (only a ``USED`` registry event); a lock and
its fee cannot be one atomic rule; independent-loan repayment is conditional on
delivery; a bank's old-project loss is an external host fact; public history /
role review explanations are blue-gold-bound and return empty/no-scenario here.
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
    CLUE_MARKER, HOLDER, Market,
    OLD_PROJECT, PUBLIC_DELIVERED_TEXT, PUBLIC_NOT_DELIVERED_TEXT,
    PUBLIC_ONLINE_TEXT, RETAIL, RETAIL_OFFER,
    RIGHT_ID, RIGHT_KIND, T0,
    T1, T1_10, T1_20,
    T1_30, T1_40, T2,
    T3, T3_10, T3_15,
    T_AFTER, T_END, U_ATLAS,
    U_BANK, U_HOLDER, U_ORACLE,
    U_RETAIL, U_VECTOR, VECTOR,
    atlas_bid_plan, bank_decision, cash_leg,
    holder_decision, once_rule, reseller_decision,
    right_leg, settled_gate, state_fingerprint,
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


def _codes(items) -> list[str]:
    return [str(item.get("code")) for item in (items or [])]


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




def _direct_play(env: _Env, *, kind: str = RIGHT_KIND, right_id: str = RIGHT_ID):
    """Direct purchase 60k -> client delivery 150k -> actual use (T1/T2/T3)."""
    room, m = _new_market(env, right_kind=kind, right_id=right_id)
    m.publish_opening()
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    holder_visible = [
        {"buyer": "Retail", "price": RETAIL_OFFER},
        {"buyer": "Atlas", "price": ATLAS_CASH},
    ]
    holder_dec = holder_decision(firm_offers=holder_visible)
    assert holder_dec["decision"] == "ACCEPT"
    assert holder_dec["buyer"] == "Atlas" and holder_dec["price"] == ATLAS_CASH
    assert "Vector" not in json.dumps(holder_dec["visible_evidence"], ensure_ascii=False)
    plan = atlas_bid_plan(own_cash=m.cash(ATLAS), visible_holder_best=RETAIL_OFFER)
    assert plan["decision"] == "BID" and plan["bid"] == ATLAS_CASH
    assert plan["needs_financing"] is False
    m.decisions.update({"holder_t1": holder_dec, "atlas_plan": plan})

    sale = _open(
        m,
        title="window purchase (direct)",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        legs=[
            cash_leg(ATLAS, HOLDER, ATLAS_CASH),
            right_leg(HOLDER, ATLAS, m.right_id),
        ],
    )
    env.set_time(T1_30)
    m.run(sale, U_ATLAS)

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
        legs=[
            cash_leg(CLIENT, ATLAS, CLIENT_PRICE),
            right_leg(ATLAS, CLIENT, m.right_id),
        ],
    )
    m.run(delivery, U_ATLAS)
    result = m.publish_delivery_result(delivery_cid=delivery, at=T3)
    m.decisions["delivery_result"] = result
    return room, m, {"sale": sale, "delivery": delivery}



# ===========================================================================
# 1. Direct purchase, client delivery, actual use, read-only explanations
# ===========================================================================


def test_direct_purchase_and_client_delivery_explanations_match_ledger(env):
    room, m, ids = _direct_play(env)
    sale, delivery = ids["sale"], ids["delivery"]

    # -- cash, rights, versions after closing + delivery -------------------
    assert m.cash_map([ATLAS, HOLDER, CLIENT, VECTOR, BANK, U_ATLAS]) == {
        ATLAS: 150000.0,
        HOLDER: 60000.0,
        CLIENT: 10000.0,
        VECTOR: 100000.0,
        BANK: 120000.0,
        U_ATLAS: 5000.0,
    }
    right = m.right_row()
    assert right["holder_id"] == CLIENT and right["status"] == "ACTIVE" and int(right["version"]) == 3
    assert m.contract(sale).status == "SETTLED" and m.contract(delivery).status == "SETTLED"

    sale_sid = m.settlement_id(sale, "r_close")
    assert m.cash_ledger_for(sale_sid) == [(ATLAS, -60000.0), (HOLDER, 60000.0)]
    sale_right_rows = sorted(
        (row["account_id"], round(float(row["delta"]), 2))
        for row in m.ledger(sale_sid)
        if row["asset_type"] == "RIGHT"
    )
    assert sale_right_rows == [(ATLAS, 1.0), (HOLDER, -1.0)]

    delivery_sid = m.settlement_id(delivery, "r_deliver")
    assert m.cash_ledger_for(delivery_sid) == [(CLIENT, -150000.0), (ATLAS, 150000.0)]
    delivery_right_rows = sorted(
        (row["account_id"], round(float(row["delta"]), 2))
        for row in m.ledger(delivery_sid)
        if row["asset_type"] == "RIGHT"
    )
    assert delivery_right_rows == [(CLIENT, 1.0), (ATLAS, -1.0)]

    # -- before use: transfer is not proof of use (G4 evidence discipline) --
    ex_delivery_before = explain_contract_execution(delivery, observer=U_ATLAS, rule_id="r_deliver")
    assert ex_delivery_before["status"] == "ok"
    assert ex_delivery_before["claims"]["can_claim_rights_transferred"] is True
    assert ex_delivery_before["claims"]["can_claim_right_used"] is False
    assert ex_delivery_before["claims"]["right_use_event_present"] is False
    assert "right_use_not_evidenced" in _codes(ex_delivery_before["unknowns"])

    env.set_time(T3_10)
    consumed = m.consume_by_client(at=T3_10)
    assert consumed["event_type"] == "USED"
    assert m.right_row()["status"] == "USED" and int(m.right_row()["version"]) == 4
    # Actual use is an authoritative registry receipt, not a cash movement.
    assert m.cash_map([ATLAS, CLIENT]) == {ATLAS: 150000.0, CLIENT: 10000.0}

    ex_delivery_after = explain_contract_execution(delivery, observer=U_ATLAS, rule_id="r_deliver")
    assert ex_delivery_after["claims"]["can_claim_right_used"] is False
    assert ex_delivery_after["claims"]["right_use_event_present"] is True
    used_events = ex_delivery_after["rights"]["usage"]["used_events"]
    assert len(used_events) >= 1
    assert ex_delivery_after["claims"]["can_claim_money_arrived"] is True
    assert ex_delivery_after["actual"]["cash_total"] == pytest.approx(CLIENT_PRICE)

    # -- read-only explanation sweep ---------------------------------------
    env.set_time(T_END)
    before = state_fingerprint()

    ex_atlas = explain_contract_execution(sale, observer=U_ATLAS, rule_id="r_close")
    ex_holder = explain_contract_execution(sale, observer=U_HOLDER, rule_id="r_close")
    contract_view = explain_contract(sale, observer=U_ATLAS)
    atlas_period = explain_account_period(ATLAS, observer=U_ATLAS, from_at=T0, to_at=T_END)
    compare = compare_account_paths(
        ATLAS,
        observer=U_ATLAS,
        from_at=T0,
        to_at=T_END,
        baselines=[
            {
                "label": "abandon: no purchase, no delivery",
                "opening_cash": ATLAS_CASH,
                "flows": [],
                "starting_point": "start of period",
                "assumptions": ["Atlas never buys the window and never delivers"],
            }
        ],
    )
    public_history = explain_public_history(as_of=T_END)
    role_review = explain_role_review("bank", observer=U_BANK, as_of=T_END)

    # Querying explanations changes nothing: no ledger, right, contract, event
    # or news write, not even an expiry refresh.
    assert state_fingerprint() == before

    assert ex_atlas["status"] == "ok"
    assert ex_atlas["execution"]["execution_state"] == "executed_paid"
    assert ex_atlas["claims"]["can_claim_money_arrived"] is True
    assert ex_atlas["claims"]["can_claim_rights_transferred"] is True
    assert ex_atlas["claims"]["can_claim_right_used"] is False
    assert ex_atlas["actual"]["state"] == "paid"
    assert ex_atlas["actual"]["cash_total"] == pytest.approx(ATLAS_CASH)
    assert ex_atlas["formula"]["cash_total"] == pytest.approx(ATLAS_CASH)
    assert ex_atlas["settlement"]["contract_status_current"] == "SETTLED"
    assert any(t["version"] == 2 for t in ex_atlas["rights"]["transfers"])
    assert any(t["after"]["holder"] == ATLAS for t in ex_atlas["rights"]["transfers"])
    # Atlas reads its own cash availability, but the holder's right availability
    # is another account's private fact and is redacted.
    avail_atlas = _availability(ex_atlas)
    assert avail_atlas[(ATLAS, "CASH")]["available"] == pytest.approx(ATLAS_CASH)
    assert avail_atlas[(ATLAS, "CASH")]["reason"] == "ok"
    assert avail_atlas[(HOLDER, "RIGHT")]["available"] is None
    assert avail_atlas[(HOLDER, "RIGHT")]["permission"] == "insufficient_permission"
    assert ex_atlas["coverage"]["redacted"] is True
    assert ex_atlas["coverage"]["complete"] is False

    # The holder sees its own right availability; the buyer's cash is redacted.
    avail_holder = _availability(ex_holder)
    assert avail_holder[(HOLDER, "RIGHT")]["available"] == pytest.approx(1.0)
    assert avail_holder[(HOLDER, "RIGHT")]["reason"] == "ok"
    assert avail_holder[(ATLAS, "CASH")]["available"] is None
    assert avail_holder[(ATLAS, "CASH")]["permission"] == "insufficient_permission"
    assert ex_holder["actual"]["cash_total"] == pytest.approx(ATLAS_CASH)
    assert ex_holder["claims"]["cash_arrived_for"] == [HOLDER]

    assert contract_view["status"] == "ok"
    assert contract_view["control"]["status"] == "no_pending_rules"
    assert contract_view["executed_count"] == 1
    assert contract_view["claims"]["can_claim_money_arrived"] is True
    assert contract_view["claims"]["can_claim_rights_transferred"] is True
    assert contract_view["claims"]["can_claim_right_used"] is False

    assert atlas_period["status"] == "ok"
    recon = atlas_period["reconciliation"]
    assert recon["cash_delta_period"] == pytest.approx(90000.0)
    assert recon["cash_closing"] == pytest.approx(150000.0)
    assert recon["cash_opening_implied"] == pytest.approx(60000.0)
    assert recon["cash_identity_holds"] is True
    atlas_rights = atlas_period["rights"]
    assert atlas_rights["by_credential"][m.right_id]["transfers_in"] == 1
    assert atlas_rights["by_credential"][m.right_id]["transfers_out"] == 1

    # Bounded comparison is hypothetical, read-only and keeps actual separate.
    assert compare["status"] == "ok"
    assert compare["comparison"]["writes_ledger"] is False
    b0 = compare["comparison"]["baselines"][0]
    assert b0["ending_cash"] == pytest.approx(ATLAS_CASH)
    assert compare["comparison"]["actual"]["cash_ending"] == pytest.approx(150000.0)
    assert b0["actual_advantage_vs_baseline"] == pytest.approx(90000.0)
    assert b0["is_hypothetical"] is True

    # Public history / role review are blue-gold-bound: a compute room yields
    # no blue-gold chronicle and no fabricated review, and leaks nothing.
    assert public_history["status"] == "ok" and public_history["entries"] == []
    assert role_review["status"] == "no_scenario"
    assert "plan" not in role_review

    # -- news boundaries ---------------------------------------------------
    public_text = m.public_text()
    assert m.tender_text in public_text
    assert PUBLIC_ONLINE_TEXT in public_text
    assert PUBLIC_DELIVERED_TEXT in public_text
    for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, "60000", "55000", "150000"):
        assert needle not in public_text, f"public feed leaked {needle!r}"
    assert "60000" in m.inbox_text(U_HOLDER)  # Atlas's private offer reached holder
    assert "55000" in m.inbox_text(U_HOLDER)  # retail's private offer reached holder
    assert CLUE_MARKER in m.inbox_text(U_ORACLE)
    assert CLUE_MARKER not in m.inbox_text(U_ATLAS)
    assert CLUE_MARKER not in m.inbox_text(U_HOLDER)
    assert BANK_EXPOSURE_MARKER in m.inbox_text(U_BANK)
    assert BANK_EXPOSURE_MARKER not in m.inbox_text(U_ATLAS)
    assert BANK_EXPOSURE_MARKER not in m.inbox_text(U_HOLDER)
    assert BANK_EXPOSURE_MARKER not in m.inbox_text(U_VECTOR)

    # -- observer authorisation on explanations ----------------------------
    denied = explain_contract(sale, observer=U_VECTOR)
    missing = explain_contract(str(uuid4()), observer=U_VECTOR)
    assert denied["status"] == "denied" and denied == missing
    denied_blob = json.dumps(denied, ensure_ascii=False)
    for secret in ("window purchase", "direct", RIGHT_ID, "60000", "retail"):
        assert secret not in denied_blob
    public_ex = explain_contract(sale, observer="public", audience="public")
    assert public_ex["status"] == "redacted"
    public_blob = json.dumps(public_ex, ensure_ascii=False)
    for secret in ("window purchase", RIGHT_ID, "60000", U_ATLAS, U_HOLDER):
        assert secret not in public_blob

    # Another party cannot read Atlas's account period; only its controller can.
    denied_period = explain_account_period(ATLAS, observer=U_VECTOR, from_at=T0, to_at=T_END)
    missing_period = explain_account_period("project:does-not-exist", observer=U_VECTOR, from_at=T0, to_at=T_END)
    assert denied_period["status"] == "denied" and denied_period == missing_period
    assert explain_account_period(ATLAS, observer=U_BANK, from_at=T0, to_at=T_END)["status"] == "denied"
    # A party can read the execution receipt and the settlement event it links.
    settlement_view = explain_settlement_event(sale_sid, observer=U_ATLAS)
    assert settlement_view["status"] == "ok"
    assert settlement_view["actual"]["cash_total"] == pytest.approx(ATLAS_CASH)
    assert settlement_view["claims"]["can_claim_money_arrived"] is True
    assert explain_settlement_event(sale_sid, observer=U_VECTOR)["status"] == "denied"




# ===========================================================================
# 4. One visible competitor offer changes holder decision and financing
# ===========================================================================


def _visible_bid_play(env: _Env, *, vector_bid: float | None):
    room, m = _new_market(env)
    m.publish_opening(vector_ceiling=85000.0)
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    if vector_bid is not None:
        m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=vector_bid, at=T1, public=True)

    visible_offers = [
        {"buyer": "Retail", "price": RETAIL_OFFER},
        {"buyer": "Atlas", "price": ATLAS_CASH},
    ]
    if vector_bid is not None:
        visible_offers.append({"buyer": "Vector", "price": vector_bid})
    pre = holder_decision(firm_offers=visible_offers)
    m.decisions["holder_pre"] = pre

    # Atlas's own 60k offer does not count as a competing offer in its plan.
    competing = [offer for offer in visible_offers if offer["buyer"] != "Atlas"]
    best_visible = max(offer["price"] for offer in competing) if competing else 0.0
    plan = atlas_bid_plan(own_cash=m.cash(ATLAS), visible_holder_best=best_visible)
    m.decisions["atlas_plan"] = plan

    bank_dec = None
    if plan["needs_financing"]:
        bank_dec = bank_decision(
            old_exposure=BANK_OLD_EXPOSURE,
            available_cash=m.cash(BANK),
            requested=plan["requested_financing"],
            visible_public_bid=vector_bid,
        )
        assert bank_dec["decision"] == "APPROVE"
        m.decisions["bank"] = bank_dec
        m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=plan["bid"], at=T1)
        final_offers = visible_offers + [{"buyer": "Atlas", "price": plan["bid"]}]
        # holder's own offer list is what it can see; the earlier Atlas 60k is
        # superseded by Atlas's improved 90k quote
        final_offers = [o for o in final_offers if not (o["buyer"] == "Atlas" and o["price"] == ATLAS_CASH)]
    else:
        final_offers = visible_offers
    final = holder_decision(firm_offers=final_offers)
    m.decisions["holder_final"] = final
    assert final["decision"] == "ACCEPT"

    env.set_time(T1_20)
    if bank_dec is not None:
        closing = _open(
            m,
            title="window purchase (bank direct-pay)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_BANK, U_HOLDER],
            creator=U_ATLAS,
            legs=[
                cash_leg(ATLAS, HOLDER, ATLAS_CASH),
                cash_leg(BANK, HOLDER, plan["bid"] - ATLAS_CASH),
                right_leg(HOLDER, ATLAS, m.right_id),
            ],
        )
        env.set_time(T1_40)
        m.run(closing, U_ATLAS)
    else:
        closing = _open(
            m,
            title="window purchase (direct)",
            rule_id="r_close",
            label="closing",
            parties=[U_ATLAS, U_HOLDER],
            creator=U_ATLAS,
            legs=[cash_leg(ATLAS, HOLDER, plan["bid"]), right_leg(HOLDER, ATLAS, m.right_id)],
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
    repayment = None
    if bank_dec is not None:
        repayment = _open(
            m,
            title="loan repayment (conditional on client delivery)",
            rule_id="r_repay",
            label="repayment",
            parties=[U_ATLAS, U_BANK],
            creator=U_BANK,
            condition=settled_gate(delivery),
            legs=[cash_leg(ATLAS, BANK, bank_dec["repayment"])],
        )
        env.set_time(T3_15)
        m.run(repayment, U_BANK)
    return {
        "room": room,
        "market": m,
        "closing": closing,
        "delivery": delivery,
        "repayment": repayment,
        "decisions": dict(m.decisions),
    }


def test_one_visible_competitor_offer_changes_holder_decision_and_financing(env):
    direct = _visible_bid_play(env, vector_bid=None)
    m_a = direct["market"]
    dec_a = direct["decisions"]
    assert dec_a["holder_pre"]["decision"] == "ACCEPT"
    assert dec_a["holder_pre"]["buyer"] == "Atlas" and dec_a["holder_pre"]["price"] == ATLAS_CASH
    assert dec_a["atlas_plan"]["bid"] == ATLAS_CASH and dec_a["atlas_plan"]["needs_financing"] is False
    assert "bank" not in dec_a
    assert m_a.cash_map([ATLAS, HOLDER, BANK, VECTOR, CLIENT]) == {
        ATLAS: 150000.0,
        HOLDER: 60000.0,
        BANK: 120000.0,
        VECTOR: 100000.0,
        CLIENT: 10000.0,
    }
    assert m_a.right_row()["holder_id"] == CLIENT and int(m_a.right_row()["version"]) == 3

    contested = _visible_bid_play(env, vector_bid=85000.0)
    m_b = contested["market"]
    dec_b = contested["decisions"]
    # Holder's pre-response best changed because a public 85k bid became visible.
    assert dec_b["holder_pre"]["decision"] == "ACCEPT"
    assert dec_b["holder_pre"]["buyer"] == "Vector" and dec_b["holder_pre"]["price"] == 85000.0
    assert any(
        offer["buyer"] == "Vector" and offer["price"] == 85000.0
        for offer in dec_b["holder_pre"]["visible_evidence"]["firm_offers"]
    )
    # Atlas sees the same public bid, raises its quote and needs 30k financing.
    assert dec_b["atlas_plan"]["bid"] == 90000.0 and dec_b["atlas_plan"]["needs_financing"] is True
    assert dec_b["bank"]["decision"] == "APPROVE" and dec_b["bank"]["principal"] == 30000.0
    assert dec_b["holder_final"]["decision"] == "ACCEPT"
    assert dec_b["holder_final"]["buyer"] == "Atlas" and dec_b["holder_final"]["price"] == 90000.0
    assert m_b.cash_map([ATLAS, HOLDER, BANK, VECTOR, CLIENT]) == {
        ATLAS: 115000.0,
        HOLDER: 90000.0,
        BANK: 125000.0,
        VECTOR: 100000.0,
        CLIENT: 10000.0,
    }
    assert m_b.right_row()["holder_id"] == CLIENT and int(m_b.right_row()["version"]) == 3

    # Capture the no-bid room before reading the contested room (each room has
    # its own SQLite file behind room_id_var).
    with env.use(direct["room"]):
        env.set_time(T_END)
        public_a = m_a.public_text()
        inbox_holder_a = m_a.inbox_text(U_HOLDER)
        ex_a = explain_contract_execution(direct["closing"], observer=U_ATLAS, rule_id="r_close")
        denied_bank_a = explain_contract(direct["closing"], observer=U_BANK)["status"]
    with env.use(contested["room"]):
        env.set_time(T_END)
        public_b = m_b.public_text()
        inbox_holder_b = m_b.inbox_text(U_HOLDER)
        inbox_vector_b = m_b.inbox_text(U_VECTOR)
        ex_b = explain_contract_execution(contested["closing"], observer=U_ATLAS, rule_id="r_close")
        bank_view_b = explain_contract(contested["closing"], observer=U_BANK)["status"]

    # Only one input differs: Vector's visible public bid (none -> 85,000).
    assert "85000" not in public_a and "85000" in public_b
    # The private old exposure, clue and improved Atlas offer stay private in B.
    for needle in (BANK_EXPOSURE_MARKER, CLUE_MARKER, "90000", "60000", "35000"):
        assert needle not in public_b, f"public feed leaked {needle!r}"
    assert "Atlas 出价 60000" in inbox_holder_a
    assert "Atlas 出价 90000" in inbox_holder_b
    assert "Atlas 出价 90000" not in inbox_vector_b
    assert "Atlas 出价 90000" not in public_b

    # Outcome is different but internally consistent: in both worlds the client
    # receives the window and pays; the holder, bank and Atlas shares differ.
    assert ex_a["actual"]["cash_total"] == pytest.approx(60000.0)
    assert ex_b["actual"]["cash_total"] == pytest.approx(90000.0)
    assert ex_a["claims"]["cash_paid_by"] == [ATLAS]
    assert ex_b["claims"]["cash_paid_by"] == [ATLAS, BANK]
    assert ex_a["formula"]["cash_total"] == pytest.approx(60000.0)
    assert ex_b["formula"]["cash_total"] == pytest.approx(90000.0)
    # Bank is not party to the no-financing closing; its view is denied.
    assert denied_bank_a == "denied"
    assert bank_view_b == "ok"
    # Replay determinism is covered in test 11; here the two worlds differ only
    # by the public bid input and both stay consistent with their ledgers.




# ===========================================================================
# 5. Early resale / assignment chain and stale seller
# ===========================================================================


def test_early_resale_chain_assigns_window_and_stale_seller_gets_nothing(env):
    room, m = _new_market(env)
    m.publish_opening(vector_ceiling=100000.0)
    env.set_time(T1)
    # Only the ordinary buyer is present in the first round.
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    dec_retail = holder_decision(firm_offers=[{"buyer": "Retail", "price": RETAIL_OFFER}])
    assert dec_retail["decision"] == "ACCEPT" and dec_retail["buyer"] == "Retail"
    early_sale = _open(
        m,
        title="early sale to ordinary buyer",
        rule_id="r_close",
        label="early_sale",
        parties=[U_RETAIL, U_HOLDER],
        creator=U_HOLDER,
        legs=[cash_leg(RETAIL, HOLDER, RETAIL_OFFER), right_leg(HOLDER, RETAIL, m.right_id)],
    )
    env.set_time(T1_10)
    m.run(early_sale, U_RETAIL)
    assert m.contract(early_sale).status == "SETTLED"
    assert m.right_row()["holder_id"] == RETAIL and int(m.right_row()["version"]) == 2
    assert m.cash(RETAIL) == 0.0 and m.cash(HOLDER) == RETAIL_OFFER
    assert m.cash(ATLAS) == ATLAS_CASH, "Atlas was not in the first round"

    # Atlas arrives later and buys the already-resold window from Retail at 60k.
    env.set_time(T1_20)
    m.send_offer(
        buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1_20, to_player=U_RETAIL
    )
    resale_dec = reseller_decision(
        cost_basis=RETAIL_OFFER, offers=[{"buyer": "Atlas", "price": ATLAS_CASH}]
    )
    assert resale_dec["decision"] == "ASSIGN" and resale_dec["buyer"] == "Atlas"
    assert resale_dec["price"] == ATLAS_CASH
    resale = _open(
        m,
        title="resale / assignment to Atlas",
        rule_id="r_close",
        label="resale",
        parties=[U_ATLAS, U_RETAIL],
        creator=U_RETAIL,
        legs=[cash_leg(ATLAS, RETAIL, ATLAS_CASH), right_leg(RETAIL, ATLAS, m.right_id)],
    )
    env.set_time(T1_30)
    m.run(resale, U_ATLAS)
    assert m.contract(resale).status == "SETTLED"
    assert m.right_row()["holder_id"] == ATLAS and int(m.right_row()["version"]) == 3
    assert m.cash_map([ATLAS, RETAIL, HOLDER]) == {
        ATLAS: 0.0,
        RETAIL: 60000.0,
        HOLDER: RETAIL_OFFER,
    }

    env.set_time(T2)
    m.publish_node_status(online=True, at=T2)
    env.set_time(T3)
    delivery = _open(
        m,
        title="client delivery after resale",
        rule_id="r_deliver",
        label="delivery",
        parties=[U_ATLAS, CLIENT],
        creator=U_ATLAS,
        legs=[cash_leg(CLIENT, ATLAS, CLIENT_PRICE), right_leg(ATLAS, CLIENT, m.right_id)],
    )
    m.run(delivery, U_ATLAS)
    m.publish_delivery_result(delivery_cid=delivery, at=T3)
    assert m.right_row()["holder_id"] == CLIENT and int(m.right_row()["version"]) == 4
    assert m.cash_map([ATLAS, RETAIL, HOLDER, CLIENT]) == {
        ATLAS: CLIENT_PRICE,
        RETAIL: 60000.0,
        HOLDER: RETAIL_OFFER,
        CLIENT: 10000.0,
    }
    right_events = m.right_events()
    assert [e["event_type"] for e in right_events] == ["ISSUED", "TRANSFERRED", "TRANSFERRED", "TRANSFERRED"]
    assert [int(e["version"]) for e in right_events] == [1, 2, 3, 4]
    holders = [e.get("to_holder") for e in right_events[1:]]
    assert holders == [RETAIL, ATLAS, CLIENT]

    # The original holder (no longer owner) attempts a stale 90k sale to Vector:
    # it must be blocked atomically, with no ghost debit and no second transfer.
    env.set_time(T3_10)
    stale = _open(
        m,
        title="stale holder sale to Vector (invalid)",
        rule_id="r_close",
        label="stale",
        parties=[U_VECTOR, U_HOLDER],
        creator=U_VECTOR,
        legs=[cash_leg(VECTOR, HOLDER, 90000.0), right_leg(HOLDER, VECTOR, m.right_id)],
    )
    env.set_time(T3_15)
    m.run(stale, U_VECTOR)
    _assert_no_half_payment(m, stale, "r_close")
    assert m.cash(VECTOR) == 100000.0 and m.cash(HOLDER) == RETAIL_OFFER
    assert m.right_row()["holder_id"] == CLIENT and int(m.right_row()["version"]) == 4
    raw_stale = _admin_receipts(m, stale, "r_close")
    raw_avail = {
        (item["from"], item["asset_type"]): item
        for item in raw_stale["transfer_evidence"].get("availability", [])
    }
    assert raw_avail[(HOLDER, "RIGHT")]["reason"] == "right_not_held"
    assert raw_stale["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)

    env.set_time(T_END)
    ex_holder = explain_contract_execution(stale, observer=U_HOLDER, rule_id="r_close")
    assert ex_holder["claims"]["can_claim_money_arrived"] is False
    assert ex_holder["actual"]["cash_total"] == 0.0
    assert "right_not_held" in ex_holder["default_evidence"]["reason_codes"]
    # Vector only controls its own cash; the holder's right reason is redacted
    # and never used to signal the seller's private position.
    ex_vector = explain_contract_execution(stale, observer=U_VECTOR, rule_id="r_close")
    assert ex_vector["claims"]["can_claim_money_arrived"] is False
    assert ex_vector["actual"]["cash_total"] == 0.0
    vector_avail = _availability(ex_vector)
    assert vector_avail[(VECTOR, "CASH")]["available"] == pytest.approx(100000.0)
    assert vector_avail[(VECTOR, "CASH")]["reason"] == "ok"
    assert vector_avail[(HOLDER, "RIGHT")]["available"] is None
    assert "insufficient_permission" in ex_vector["default_evidence"]["reason_codes"]
    vector_blob = json.dumps(
        {k: v for k, v in ex_vector.items() if k != "recorded_claims"}, ensure_ascii=False
    )
    assert "right_not_held" not in vector_blob

    # Public feed has no private offers or amounts; delivery is confirmed.
    public_text = m.public_text()
    assert PUBLIC_ONLINE_TEXT in public_text and PUBLIC_DELIVERED_TEXT in public_text
    for needle in ("55000", "60000", "90000", CLUE_MARKER, BANK_EXPOSURE_MARKER):
        assert needle not in public_text, f"public feed leaked {needle!r}"
    assert "Atlas 出价 60000" in m.inbox_text(U_RETAIL)
    assert "Atlas 出价 60000" not in m.inbox_text(U_VECTOR)




# ===========================================================================
# 9. Bank's visible old exposure, refusal, unsigned draft, abandon
# ===========================================================================


def _bank_exposure_play(env: _Env, *, old_exposure: float):
    room, m = _new_market(env)
    m.publish_opening(bank_old_exposure=old_exposure, vector_ceiling=85000.0)
    env.set_time(T1)
    m.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    m.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)

    plan = atlas_bid_plan(own_cash=m.cash(ATLAS), visible_holder_best=85000.0)
    assert plan["bid"] == 90000.0 and plan["needs_financing"] is True
    bank_dec = bank_decision(
        old_exposure=old_exposure,
        available_cash=m.cash(BANK),
        requested=plan["requested_financing"],
        visible_public_bid=85000.0,
    )
    assert bank_dec["visible_evidence"]["old_exposure"] == old_exposure
    m.decisions.update({"atlas_plan": plan, "bank": bank_dec})

    holder_pre = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
            {"buyer": "Vector", "price": 85000.0},
        ]
    )
    assert holder_pre["decision"] == "ACCEPT" and holder_pre["buyer"] == "Vector"
    m.decisions["holder_pre"] = holder_pre

    if bank_dec["decision"] == "REFUSE":
        # Atlas cannot fund a 90k bid.  It prepares a financing closing but the
        # bank does not sign; the draft must never activate or pay.
        draft = _open(
            m,
            title="unsigned financing draft (bank did not sign)",
            rule_id="r_close",
            label="unsigned_draft",
            parties=[U_ATLAS, U_BANK, U_HOLDER],
            creator=U_ATLAS,
            signers=[U_ATLAS, U_HOLDER],
            activate=False,
            legs=[
                cash_leg(ATLAS, HOLDER, ATLAS_CASH),
                cash_leg(BANK, HOLDER, BANK_CAP),
                right_leg(HOLDER, ATLAS, m.right_id),
            ],
        )
        assert m.contract(draft).status == "DRAFT"
        assert set(m.contract(draft).signed_parties) == {U_ATLAS, U_HOLDER}
        with pytest.raises(ValueError):
            m.activate(draft, U_ATLAS)
        with pytest.raises(ValueError):
            m.run(draft, U_ATLAS)
        assert m.contract(draft).status == "DRAFT"
        assert m.ledger() == [] or all(
            row["event_id"] not in {draft} for row in m.ledger()
        )
        assert m.cash_map([ATLAS, BANK, HOLDER]) == {
            ATLAS: 60000.0,
            BANK: 120000.0,
            HOLDER: 0.0,
        }
        assert m.right_row()["holder_id"] == HOLDER and int(m.right_row()["version"]) == 1

        # Atlas abandons; holder sells to the best visible offer, Vector 85k.
        sale = _open(
            m,
            title="Vector purchase (Atlas abandoned)",
            rule_id="r_close",
            label="vector_sale",
            parties=[U_VECTOR, U_HOLDER],
            creator=U_VECTOR,
            legs=[cash_leg(VECTOR, HOLDER, 85000.0), right_leg(HOLDER, VECTOR, m.right_id)],
        )
        env.set_time(T1_40)
        m.run(sale, U_VECTOR)
        env.set_time(T2)
        m.publish_node_status(online=True, at=T2)
        env.set_time(T3)
        m.publish_delivery_result(delivery_cid=None, at=T3)
        return {
            "room": room,
            "market": m,
            "decisions": dict(m.decisions),
            "draft": draft,
            "sale": sale,
            "delivery": None,
            "repayment": None,
        }

    # Bank approves 30k direct-pay.  Atlas raises to 90k; holder accepts.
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
    m.decisions["holder_final"] = holder_final
    closing = _open(
        m,
        title="window purchase (bank direct-pay, old exposure)",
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
        title="client delivery (financed)",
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
        legs=[cash_leg(ATLAS, BANK, bank_dec["repayment"])],
    )
    env.set_time(T3_15)
    m.run(repayment, U_BANK)
    return {
        "room": room,
        "market": m,
        "decisions": dict(m.decisions),
        "draft": None,
        "sale": closing,
        "delivery": delivery,
        "repayment": repayment,
    }


def test_bank_visible_exposure_changes_decision_and_refusal_abandons_cleanly(env):
    refused = _bank_exposure_play(env, old_exposure=0.0)
    m_r = refused["market"]
    assert refused["decisions"]["bank"]["decision"] == "REFUSE"
    assert refused["decisions"]["bank"]["visible_evidence"]["old_exposure"] == 0.0
    assert refused["decisions"]["holder_pre"]["decision"] == "ACCEPT"
    assert refused["decisions"]["holder_pre"]["buyer"] == "Vector"
    assert refused["draft"] is not None and m_r.contract(refused["draft"]).status == "DRAFT"
    assert m_r.contract(refused["sale"]).status == "SETTLED"
    assert m_r.right_row()["holder_id"] == VECTOR and int(m_r.right_row()["version"]) == 2
    assert m_r.cash_map([ATLAS, VECTOR, HOLDER, BANK, CLIENT, OLD_PROJECT]) == {
        ATLAS: 60000.0,
        VECTOR: 15000.0,
        HOLDER: 85000.0,
        BANK: 120000.0,
        CLIENT: 160000.0,
        OLD_PROJECT: 0.0,
    }
    # The unsigned draft has no ledger rows: only Vector's settled sale moved money.
    refused_sale_sid = m_r.settlement_id(refused["sale"], "r_close")
    assert {row["event_id"] for row in m_r.ledger()} == {refused_sale_sid}
    assert PUBLIC_NOT_DELIVERED_TEXT in m_r.public_text()
    assert PUBLIC_DELIVERED_TEXT not in m_r.public_text()
    # The bank's private brief differs; public output never reveals exposure.
    assert BANK_EXPOSURE_MARKER not in m_r.inbox_text(U_BANK)
    assert BANK_EXPOSURE_MARKER not in m_r.public_text()
    # Capture the refused room before creating the approved room.
    refused_holder_cash = m_r.cash(HOLDER)
    refused_atlas_cash = m_r.cash(ATLAS)
    refused_right_holder = m_r.right_row()["holder_id"]
    env.set_time(T_END)
    refused_draft_denied_bank = explain_contract(refused["draft"], observer=U_BANK)["status"]
    refused_draft_denied_vector = explain_contract(refused["draft"], observer=U_VECTOR)["status"]

    approved = _bank_exposure_play(env, old_exposure=BANK_OLD_EXPOSURE)
    m_a = approved["market"]
    assert approved["decisions"]["bank"]["decision"] == "APPROVE"
    assert approved["decisions"]["bank"]["visible_evidence"]["old_exposure"] == BANK_OLD_EXPOSURE
    assert approved["decisions"]["bank"]["principal"] == 30000.0
    assert approved["decisions"]["holder_final"]["buyer"] == "Atlas"
    assert approved["decisions"]["holder_final"]["price"] == 90000.0
    assert m_a.contract(approved["sale"]).status == "SETTLED"
    assert m_a.contract(approved["delivery"]).status == "SETTLED"
    assert m_a.contract(approved["repayment"]).status == "SETTLED"
    assert m_a.right_row()["holder_id"] == CLIENT and int(m_a.right_row()["version"]) == 3
    assert m_a.cash_map([ATLAS, VECTOR, HOLDER, BANK, CLIENT, OLD_PROJECT]) == {
        ATLAS: 115000.0,
        VECTOR: 100000.0,
        HOLDER: 90000.0,
        BANK: 125000.0,
        CLIENT: 10000.0,
        OLD_PROJECT: 0.0,
    }
    assert PUBLIC_DELIVERED_TEXT in m_a.public_text()
    assert BANK_EXPOSURE_MARKER in m_a.inbox_text(U_BANK)
    assert BANK_EXPOSURE_MARKER not in m_a.public_text()
    assert BANK_EXPOSURE_MARKER not in m_a.inbox_text(U_ATLAS)
    assert BANK_EXPOSURE_MARKER not in m_a.inbox_text(U_HOLDER)
    assert "Atlas 出价 90000" not in m_a.public_text()

    # Same initial state, same public 85k bid, same Atlas plan; only the bank's
    # own private old exposure changes.  The bank's decision, whether Atlas
    # abandons or finances, who ends with the window, and who bears the client
    # project's outcome all differ and trace to the chosen contracts.
    assert refused["decisions"]["atlas_plan"] == approved["decisions"]["atlas_plan"]
    assert refused["decisions"]["holder_pre"] == approved["decisions"]["holder_pre"]
    assert refused_holder_cash == 85000.0 and m_a.cash(HOLDER) == 90000.0
    assert refused_atlas_cash == 60000.0 and m_a.cash(ATLAS) == 115000.0
    assert refused_right_holder == VECTOR and m_a.right_row()["holder_id"] == CLIENT

    env.set_time(T_END)
    # The bank was a named party to the unsigned draft (it was invited to sign)
    # and may read the terms it declined to sign; a non-party (Vector) cannot.
    assert refused_draft_denied_bank == "ok"
    assert refused_draft_denied_vector == "denied"
    ex_atlas_ok = explain_contract_execution(approved["sale"], observer=U_ATLAS, rule_id="r_close")
    assert ex_atlas_ok["actual"]["cash_total"] == pytest.approx(90000.0)
    assert ex_atlas_ok["claims"]["can_claim_rights_transferred"] is True
    # The refused world's public result is derived from the actual state: no
    # delivery contract, so the result cannot claim a delivery.
    assert refused["delivery"] is None and approved["delivery"] is not None




# ===========================================================================
# 10. Insufficient funds and a post-signature outflow (info_control: expiry/unsigned)
# ===========================================================================


def test_shortfall_and_post_signature_outflow_leave_no_half_payment(env):
    # ---- (A) buyer is short at execution: all-or-nothing default ------------
    room_a, m_a = _new_market(env, cash_overrides={ATLAS: 50000.0})
    m_a.publish_opening(atlas_cash=50000.0)
    env.set_time(T1)
    m_a.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_a.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    dec_short = holder_decision(
        firm_offers=[
            {"buyer": "Retail", "price": RETAIL_OFFER},
            {"buyer": "Atlas", "price": ATLAS_CASH},
        ]
    )
    assert dec_short["decision"] == "ACCEPT" and dec_short["buyer"] == "Atlas"
    short_sale = _open(
        m_a,
        title="direct purchase with short buyer",
        rule_id="r_close",
        label="sale",
        parties=[U_ATLAS, U_HOLDER],
        creator=U_ATLAS,
        legs=[cash_leg(ATLAS, HOLDER, ATLAS_CASH), right_leg(HOLDER, ATLAS, m_a.right_id)],
    )
    env.set_time(T1_30)
    m_a.run(short_sale, U_ATLAS)
    _assert_no_half_payment(m_a, short_sale, "r_close")
    assert m_a.cash_map([ATLAS, HOLDER]) == {ATLAS: 50000.0, HOLDER: 0.0}
    assert m_a.right_row()["holder_id"] == HOLDER and int(m_a.right_row()["version"]) == 1
    raw = _admin_receipts(m_a, short_sale, "r_close")
    av = {
        (item["from"], item["asset_type"]): item
        for item in raw["transfer_evidence"].get("availability", [])
    }
    assert av[(ATLAS, "CASH")]["required"] == pytest.approx(ATLAS_CASH)
    assert av[(ATLAS, "CASH")]["available"] == pytest.approx(50000.0)
    assert av[(ATLAS, "CASH")]["reason"] == "insufficient_cash"
    assert raw["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    env.set_time(T_END)
    ex_short = explain_contract_execution(short_sale, observer=U_ATLAS, rule_id="r_close")
    assert ex_short["actual"]["cash_total"] == 0.0
    assert ex_short["claims"]["can_claim_money_arrived"] is False
    assert "insufficient_cash" in ex_short["default_evidence"]["reason_codes"]
    assert _availability(ex_short)[(ATLAS, "CASH")]["available"] == pytest.approx(50000.0)
    ex_short_holder = explain_contract_execution(short_sale, observer=U_HOLDER, rule_id="r_close")
    assert _availability(ex_short_holder)[(HOLDER, "RIGHT")]["available"] == pytest.approx(1.0)
    assert _availability(ex_short_holder)[(ATLAS, "CASH")]["available"] is None
    assert "insufficient_cash" not in ex_short_holder["default_evidence"]["reason_codes"]
    assert "insufficient_permission" in ex_short_holder["default_evidence"]["reason_codes"]

    # ---- (B) bank liquidity leaves after signing: entire group defaults ------
    room_b, m_b = _new_market(env)
    m_b.publish_opening(vector_ceiling=85000.0)
    env.set_time(T1)
    m_b.send_offer(buyer="Retail", buyer_actor=U_RETAIL, price=RETAIL_OFFER, at=T1)
    m_b.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=ATLAS_CASH, at=T1)
    m_b.send_offer(buyer="Vector", buyer_actor=U_VECTOR, price=85000.0, at=T1, public=True)
    plan = atlas_bid_plan(own_cash=m_b.cash(ATLAS), visible_holder_best=85000.0)
    assert plan["bid"] == 90000.0 and plan["requested_financing"] == 30000.0
    bank_ok = bank_decision(
        old_exposure=BANK_OLD_EXPOSURE,
        available_cash=m_b.cash(BANK),
        requested=30000.0,
        visible_public_bid=85000.0,
    )
    assert bank_ok["decision"] == "APPROVE"
    m_b.send_offer(buyer="Atlas", buyer_actor=U_ATLAS, price=90000.0, at=T1)
    closing = _open(
        m_b,
        title="financed purchase (bank later loses liquidity)",
        rule_id="r_close",
        label="closing",
        parties=[U_ATLAS, U_BANK, U_HOLDER],
        creator=U_ATLAS,
        legs=[
            cash_leg(ATLAS, HOLDER, ATLAS_CASH),
            cash_leg(BANK, HOLDER, BANK_CAP),
            right_leg(HOLDER, ATLAS, m_b.right_id),
        ],
    )
    # After signing/activation, the bank pays an unrelated external obligation,
    # leaving 10k.  The closing group must not pay Atlas's 60k alone.
    env.set_time(T1_20)
    outflow = _open(
        m_b,
        title="unrelated external settlement (bank liquidity outflow)",
        rule_id="r_out",
        label="outflow",
        parties=[U_BANK, OLD_PROJECT],
        creator=U_BANK,
        legs=[cash_leg(BANK, OLD_PROJECT, 110000.0)],
    )
    m_b.run(outflow, U_BANK)
    assert m_b.cash(BANK) == 10000.0
    env.set_time(T1_30)
    m_b.run(closing, U_ATLAS)
    _assert_no_half_payment(m_b, closing, "r_close")
    assert m_b.cash_map([ATLAS, BANK, HOLDER, OLD_PROJECT]) == {
        ATLAS: 60000.0,      # Atlas was NOT debited even though it had 60k
        BANK: 10000.0,
        HOLDER: 0.0,
        OLD_PROJECT: 110000.0,
    }
    assert m_b.right_row()["holder_id"] == HOLDER and int(m_b.right_row()["version"]) == 1
    raw_b = _admin_receipts(m_b, closing, "r_close")
    av_b = {
        (item["from"], item["asset_type"]): item
        for item in raw_b["transfer_evidence"].get("availability", [])
    }
    assert av_b[(ATLAS, "CASH")]["reason"] == "ok"
    assert av_b[(BANK, "CASH")]["available"] == pytest.approx(10000.0)
    assert av_b[(BANK, "CASH")]["reason"] == "insufficient_cash"
    assert raw_b["transfer_evidence"]["fill_ratio"] == pytest.approx(0.0)
    assert raw_b["transfer_evidence"]["scaled_legs"] == []
    env.set_time(T_END)
    ex_b_atlas = explain_contract_execution(closing, observer=U_ATLAS, rule_id="r_close")
    assert ex_b_atlas["actual"]["cash_total"] == 0.0
    assert _availability(ex_b_atlas)[(ATLAS, "CASH")]["reason"] == "ok"
    assert _availability(ex_b_atlas)[(BANK, "CASH")]["available"] is None
    assert "insufficient_permission" in ex_b_atlas["default_evidence"]["reason_codes"]
    assert "insufficient_cash" not in ex_b_atlas["default_evidence"]["reason_codes"]
    ex_b_bank = explain_contract_execution(closing, observer=U_BANK, rule_id="r_close")
    assert _availability(ex_b_bank)[(BANK, "CASH")]["available"] == pytest.approx(10000.0)
    assert "insufficient_cash" in ex_b_bank["default_evidence"]["reason_codes"]

    # Both worlds: public feed never claims a delivery that did not happen.
    for m in (m_a, m_b):
        public_text = m.public_text()
        assert PUBLIC_DELIVERED_TEXT not in public_text
        for needle in (CLUE_MARKER, BANK_EXPOSURE_MARKER, "60000", "50000", "110000", "35000"):
            assert needle not in public_text, f"public feed leaked {needle!r}"
