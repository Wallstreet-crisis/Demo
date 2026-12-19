"""M1 counter-evidence timing matrix on a real room + real matching.

One identical rumor (``BLUEGOLD 主干线路中断，兑付暂停``, structured DOWN on the
same card) is broadcast at T0 to every account (human + six bot cohorts).
A same-source counter-evidence version (``BLUEGOLD 主干线路未断，兑付正常``,
structured UP, same card/source group) arrives at four different instants:

1. **before decision** (T0+5, before the 12s bot reaction deadline);
2. **same instant** (delivered_at == T0+12 == first due instant);
3. **after a resting order** (T0+20, after T0+12 bot orders exist and remain
   resting);
4. **after a fill** (T0+20, after T0+12 bot orders already filled).

Control arm: no counter-evidence — bots sell and some orders fill/rest.

What is asserted:
* control: no bot order at the delivery instant, human order exists first,
  six bot reactions run only at T0+12 (durable task per cohort);
* before/same: the first due judgment already includes both versions, conflict
  makes every bot HOLD, zero bot orders; the later counter version's own tasks
  also HOLD; the human could act immediately at T0 and the order is untouched;
* after-order: the new version is not covered by the old decision, triggers a
  fresh judgment and the real ``cancel_order`` path cancels resting orders;
  no new orders; previous fills untouched;
* after-fill: already executed ``market_trades`` and filled order rows are
  never rolled back or deleted; only remaining open quantity is cancelled.

Only production entries are used for actions: ``POST /news/broadcast``,
``POST /orders/limit``, the real ``NewsService`` service and the production
``NewsTickEngine.tick``/due handler.  The counter evidence in the "same
instant"/"after" arms is staged at an exact room instant with the real service
(and the production scheduling helper) so the assertion is deterministic.
"""
from __future__ import annotations

import random
from datetime import timedelta

import pytest

from news_time_support import EPOCH, t, timed_news_room  # noqa: F401

DOWN_TEXT = "BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。"
COUNTER_TEXT = "澄清：BLUEGOLD 主干线路未断，兑付正常，市场预期稳定。"
T0 = 60
BOT_DELAY = 12
DUE = T0 + BOT_DELAY


def _variant_ids_in(result: dict) -> set[str]:
    out: set[str] = set()
    for key in ("context_materials", "materials"):
        for item in result.get(key) or []:
            if isinstance(item, dict) and item.get("variant_id"):
                out.add(str(item["variant_id"]))
    for item in result.get("covered_variant_ids") or []:
        out.add(str(item))
    return out


def _start_rumor(h, *, text: str = DOWN_TEXT, direction: str = "DOWN"):
    card_id, v1 = h.create_material(
        actor="host",
        at=t(T0),
        symbol="BLUEGOLD",
        text=text,
        direction=direction,
    )
    h.http_broadcast(v1)
    return card_id, v1


def _human_order(h) -> dict:
    resp = h.place_limit_order(
        player="alice", symbol="BLUEGOLD", side="BUY", price=1.0, quantity=1.0
    )
    assert resp.get("order_id"), resp
    rows = h.query(
        "SELECT order_id, account_id, side, price, status, created_at FROM orders "
        "WHERE order_id = ?",
        (resp["order_id"],),
    )
    assert rows and rows[0]["account_id"] == "user:alice"
    return rows[0]


def _assert_no_orders_before_deadline(h, *, deadline: str) -> None:
    orders = h.bot_orders()
    assert orders == [], f"bots acted before the reaction deadline: {orders[:3]}"
    human = h.query(
        "SELECT created_at FROM orders WHERE account_id = 'user:alice' ORDER BY rowid ASC"
    )
    assert human and human[0]["created_at"] == t(T0).isoformat()
    assert human[0]["created_at"] < deadline


# ---------------------------------------------------------------------------
# Control arm: no counter-evidence
# ---------------------------------------------------------------------------


def test_control_human_first_then_bots_act_only_at_deadline(timed_news_room):
    random.seed(20261219)
    h = timed_news_room(
        "m1-control", players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    _card, v1 = _start_rumor(h)
    human = _human_order(h)

    # Delivery instant T0: no bot order; a real durable task per bot cohort.
    assert h.bot_orders() == []
    tasks = h.reaction_tasks()
    assert len(tasks) == 6, [(x["kind"], x["status"]) for x in tasks]
    assert all(x["kind"] == "NEWS_REACTION_BOT_BROADCAST" for x in tasks)
    assert all(x["status"] == "PENDING" for x in tasks)
    assert all(x["due_at"] == t(DUE).isoformat() for x in tasks)
    _assert_no_orders_before_deadline(h, deadline=t(DUE).isoformat())

    # Advance the room clock to the reaction deadline and run the production tick.
    h.set_clock(t(DUE))
    h.tick_at(t(DUE))
    tasks = h.wait_reaction_tasks(count=6)
    assert all(x["status"] == "DONE" for x in tasks), [(x["status"], x["result"]) for x in tasks]
    assert all(x["completed_at"] == t(DUE).isoformat() for x in tasks)
    orders = h.bot_orders()
    assert orders, "bots did not react at the delayed deadline"
    assert all(o["created_at"] == t(DUE).isoformat() for o in orders)
    assert all(o["created_at"] > human["created_at"] for o in orders)
    # Cheap followers sell on bad news; the contrarian cohort is allowed to
    # take the other side (it reads the same visible signal).
    assert any(o["side"] == "SELL" for o in orders), orders
    assert {o["account_id"] for o in orders} <= {
        "bot:ret:1", "bot:ret:2", "bot:ret:3", "bot:inst:1", "bot:inst:2", "bot:inst:3",
    }
    assert any(x["result"].get("outcome") in {"ORDERED", "FILLED"} for x in tasks)
    assert not any(x["result"].get("fallback") for x in tasks)
    # Human order was already resting and is untouched.
    human_after = h.query("SELECT status, created_at FROM orders WHERE order_id = ?", (human["order_id"],))
    assert human_after[0]["created_at"] == t(T0).isoformat()

    # A repeated tick at the same instant changes nothing (no duplicate orders).
    count_before = len(h.bot_orders())
    h.tick_at(t(DUE))
    assert len(h.bot_orders()) == count_before
    print(
        "M1-CONTROL "
        f"human={human['created_at']} bot_orders={len(orders)} "
        f"bot_times={sorted({o['created_at'] for o in orders})} tasks={len(tasks)}"
    )


# ---------------------------------------------------------------------------
# 1) Counter-evidence arrives before the decision
# ---------------------------------------------------------------------------


def test_counter_before_decision_is_seen_in_the_first_judgment(timed_news_room):
    random.seed(20261219)
    h = timed_news_room(
        "m1-before", players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    card_id, v1 = _start_rumor(h)
    human = _human_order(h)

    # Counter version authored + broadcast through the real HTTP route at T0+5.
    h.set_clock(t(T0 + 5))
    v2 = h.create_variant(
        card_id, actor="host", at=t(T0 + 5), text=COUNTER_TEXT, direction="UP"
    )
    h.http_broadcast(v2)
    assert h.bot_orders() == []
    v2_delivered = h.query(
        "SELECT delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'bot:ret:1'",
        (v2,),
    )
    assert v2_delivered and v2_delivered[0]["delivered_at"] == t(T0 + 5).isoformat()

    # T0+12: the first due judgment sees both versions -> conflict -> HOLD.
    h.set_clock(t(DUE))
    h.tick_at(t(DUE))
    v1_tasks = h.wait_reaction_tasks(count=6, variant_id=v1)
    v1_tasks = [
        x for x in v1_tasks
        if x["status"] == "DONE" and x["kind"] == "NEWS_REACTION_BOT_BROADCAST"
    ]
    assert len(v1_tasks) == 6
    assert all(x["completed_at"] == t(DUE).isoformat() for x in v1_tasks)
    for task in v1_tasks:
        assert str(v2) in _variant_ids_in(task["result"]), (
            f"{task['cohort_id']} first judgment missed counter-evidence: "
            f"{task['result'].get('context_materials')}"
        )
        ids = _variant_ids_in(task["result"])
        assert {str(v1), str(v2)} <= ids
        assert task["result"].get("outcome") == "HOLD", task["result"].get("outcome")
    assert h.bot_orders() == []

    # T0+17: the counter version's own delayed judgment also sees the conflict.
    h.set_clock(t(T0 + 5 + BOT_DELAY))
    h.tick_at(t(T0 + 5 + BOT_DELAY))
    v2_tasks = h.wait_reaction_tasks(count=6, variant_id=v2)
    v2_tasks = [x for x in v2_tasks if x["status"] == "DONE"]
    assert len(v2_tasks) == 6
    assert all(x["completed_at"] == t(T0 + 5 + BOT_DELAY).isoformat() for x in v2_tasks)
    # The later counter version uses the same conflict materials: either a new
    # HOLD judgment or a deterministic skip because the material fingerprint
    # was already decided — never a trade.
    assert all(
        x["result"].get("outcome")
        in {"HOLD", "SKIPPED_MATERIAL_UNCHANGED", "SKIPPED_DUPLICATE_VERSION"}
        for x in v2_tasks
    ), sorted({x["result"].get("outcome") for x in v2_tasks})
    assert h.bot_orders() == []
    # Human could act immediately at T0 and keeps the order.
    human_after = h.query("SELECT created_at FROM orders WHERE order_id = ?", (human["order_id"],))
    assert human_after[0]["created_at"] == t(T0).isoformat()
    print(
        "M1-BEFORE "
        f"v1_tasks={len(v1_tasks)} v2_tasks={len(v2_tasks)} bot_orders={len(h.bot_orders())} "
        f"outcomes={sorted({x['result'].get('outcome') for x in v1_tasks})}"
    )


# ---------------------------------------------------------------------------
# 2) Counter-evidence arrives at the same instant as the decision
# ---------------------------------------------------------------------------


def test_counter_at_same_instant_participates_in_the_same_tick(timed_news_room):
    random.seed(20261219)
    h = timed_news_room(
        "m1-same", players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    card_id, v1 = _start_rumor(h)
    _human_order(h)

    # Stage the counter version's real broadcast at exactly T0+12 while the
    # room clock is still at T0 (the material's delivered_at is the actual room
    # instant T0+12; its own reactions are due T0+24).
    v2 = h.create_variant(
        card_id, actor="host", at=t(DUE), text=COUNTER_TEXT, direction="UP"
    )
    staged = h.inject_broadcast(v2, at=t(DUE), actor="host")
    assert staged["delivered"] > 0
    v2_delivered = h.query(
        "SELECT delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'bot:ret:1'",
        (v2,),
    )
    assert v2_delivered and v2_delivered[0]["delivered_at"] == t(DUE).isoformat()
    assert h.bot_orders() == []
    # v1 tasks due at DUE; v2 tasks due at DUE+12.
    due_v1 = [
        x for x in h.reaction_tasks(variant_id=v1) if x["status"] == "PENDING"
    ]
    assert len(due_v1) == 6 and all(x["due_at"] == t(DUE).isoformat() for x in due_v1)

    # T0+12: same-tick judgment must already include the material delivered at
    # exactly T0+12 (delivered_at <= now) and HOLD instead of selling.
    h.set_clock(t(DUE))
    h.tick_at(t(DUE))
    v1_tasks = h.wait_reaction_tasks(count=6, variant_id=v1)
    v1_tasks = [x for x in v1_tasks if x["status"] == "DONE"]
    assert len(v1_tasks) == 6
    for task in v1_tasks:
        assert task["completed_at"] == t(DUE).isoformat()
        assert str(v2) in _variant_ids_in(task["result"])
        assert task["result"].get("outcome") == "HOLD", task["result"].get("outcome")
    assert h.bot_orders() == []

    # T0+24: counter version's own reactions also HOLD.
    h.set_clock(t(DUE + BOT_DELAY))
    h.tick_at(t(DUE + BOT_DELAY))
    v2_tasks = h.wait_reaction_tasks(count=6, variant_id=v2)
    v2_tasks = [x for x in v2_tasks if x["status"] == "DONE"]
    assert len(v2_tasks) == 6
    assert all(
        x["result"].get("outcome")
        in {"HOLD", "SKIPPED_MATERIAL_UNCHANGED", "SKIPPED_DUPLICATE_VERSION"}
        for x in v2_tasks
    ), sorted({x["result"].get("outcome") for x in v2_tasks})
    assert h.bot_orders() == []
    print(
        "M1-SAME "
        f"v1_due={t(DUE).isoformat()} v2_delivered={v2_delivered[0]['delivered_at']} "
        f"v1_tasks={len(v1_tasks)} v2_tasks={len(v2_tasks)} bot_orders={len(h.bot_orders())}"
    )


# ---------------------------------------------------------------------------
# 3) Counter-evidence arrives after resting orders exist
# ---------------------------------------------------------------------------


def test_counter_after_resting_order_triggers_real_cancel_not_new_buy(timed_news_room):
    random.seed(20261219)
    h = timed_news_room(
        "m1-after-order", players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    card_id, v1 = _start_rumor(h)
    _human_order(h)

    h.set_clock(t(DUE))
    h.tick_at(t(DUE))
    h.wait_reaction_tasks(count=6)
    first_orders = h.bot_orders()
    assert first_orders, "control step failed: bots did not order at T0+12"
    resting = [
        o for o in first_orders
        if float(o["quantity_remaining"] or 0.0) > 0.0
        and o["status"] in {"OPEN", "PARTIAL_FILLED"}
    ]
    assert resting, f"no resting bot order to cancel: {first_orders}"
    resting_ids = [o["order_id"] for o in resting]
    trades_before = h.bot_trades()
    assert trades_before, "expected at least one real fill at T0+12"
    first_task_count = len(h.reaction_tasks())

    # T0+20: counter-evidence broadcast through the real HTTP route.
    h.set_clock(t(T0 + 20))
    v2 = h.create_variant(
        card_id, actor="host", at=t(T0 + 20), text=COUNTER_TEXT, direction="UP"
    )
    h.http_broadcast(v2)
    _human_order(h)  # human remains free to act throughout

    # T0+32: counter version's delayed tasks run; new judgment cancels resting.
    h.set_clock(t(T0 + 20 + BOT_DELAY))
    h.tick_at(t(T0 + 20 + BOT_DELAY))
    v2_tasks = h.wait_reaction_tasks(count=12, variant_id=None)
    v2_tasks = [
        x for x in h.reaction_tasks(variant_id=v2) if x["status"] == "DONE"
    ]
    assert len(v2_tasks) == 6, [(x["variant_id"], x["status"]) for x in h.reaction_tasks()]
    assert all(x["result"].get("outcome") == "HOLD" for x in v2_tasks)
    cancelled_any = [x for x in v2_tasks if x["result"].get("cancelled_orders")]
    assert cancelled_any, "the new conflicting version did not cancel resting orders"

    for order_id in resting_ids:
        row = h.query(
            "SELECT status, quantity_remaining, created_at FROM orders WHERE order_id = ?",
            (order_id,),
        )[0]
        assert row["status"] == "CANCELLED", row
        assert float(row["quantity_remaining"] or 0.0) == 0.0
    # No new order was created by the conflicting version (HOLD), and fills
    # from before the counter-evidence remain intact.
    after_orders = h.bot_orders()
    assert len(after_orders) == len(first_orders), (
        f"new bot orders appeared after counter-evidence: "
        f"{[o for o in after_orders if o['order_id'] not in {x['order_id'] for x in first_orders}]}"
    )
    assert all(
        o["created_at"] == t(DUE).isoformat() for o in after_orders
    ), sorted({o["created_at"] for o in after_orders})
    trades_after = h.bot_trades()
    assert trades_after == trades_before, "resting-order cancellation altered prior fills"
    assert len(h.reaction_tasks()) == first_task_count + 6
    print(
        "M1-AFTER-ORDER "
        f"resting={len(resting_ids)} cancelled={sum(len(x['result'].get('cancelled_orders') or []) for x in v2_tasks)} "
        f"orders={len(after_orders)} trades={len(trades_after)} v2_outcomes={sorted({x['result'].get('outcome') for x in v2_tasks})}"
    )


# ---------------------------------------------------------------------------
# 4) Counter-evidence arrives after fills
# ---------------------------------------------------------------------------


def test_counter_after_fill_never_rolls_back_real_trades(timed_news_room):
    random.seed(20261219)
    h = timed_news_room(
        "m1-after-fill", players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    card_id, v1 = _start_rumor(h)
    _human_order(h)

    h.set_clock(t(DUE))
    h.tick_at(t(DUE))
    h.wait_reaction_tasks(count=6)
    first_orders = h.bot_orders()
    filled = [o for o in first_orders if o["status"] == "FILLED"]
    trades_before = h.bot_trades()
    assert filled, f"expected a fully filled bot order at T0+12: {first_orders}"
    assert trades_before, "expected real market_trades at T0+12"
    cash_before = {a: h.cash(a) for a in sorted({o["account_id"] for o in first_orders})}
    filled_ids = [o["order_id"] for o in filled]

    # T0+20: counter-evidence broadcast; T0+32 reaction.
    h.set_clock(t(T0 + 20))
    v2 = h.create_variant(
        card_id, actor="host", at=t(T0 + 20), text=COUNTER_TEXT, direction="UP"
    )
    h.http_broadcast(v2)
    h.set_clock(t(T0 + 20 + BOT_DELAY))
    h.tick_at(t(T0 + 20 + BOT_DELAY))

    h.wait_reaction_tasks(count=12)
    v2_tasks = [
        x for x in h.reaction_tasks(variant_id=v2) if x["status"] == "DONE"
    ]
    assert len(v2_tasks) == 6
    outcomes = {x["result"].get("outcome") for x in v2_tasks}
    assert "FILLED" not in outcomes and "ORDERED" not in outcomes, outcomes

    # Every already-filled order row is intact (not cancelled, not deleted).
    for order_id in filled_ids:
        row = h.query(
            "SELECT status, quantity_remaining, created_at FROM orders WHERE order_id = ?",
            (order_id,),
        )[0]
        assert row["status"] == "FILLED", row
        assert float(row["quantity_remaining"] or 0.0) == 0.0
        assert row["created_at"] == t(DUE).isoformat()
    # Executed trades are immutable: same rows, prices, quantities, timestamps.
    trades_after = h.bot_trades()
    assert trades_after == trades_before, (
        f"counter-evidence rolled back or altered trades: before={len(trades_before)} after={len(trades_after)}"
    )
    # No new bot order rows were created after the counter-evidence.
    after_orders = h.bot_orders()
    assert {o["order_id"] for o in after_orders} == {o["order_id"] for o in first_orders}
    assert all(o["created_at"] == t(DUE).isoformat() for o in after_orders)
    # Cash after the fill is unchanged by the later conflict decision (no
    # rollback / no compensating debit from holding).
    cash_after = {a: h.cash(a) for a in cash_before}
    assert cash_after == cash_before
    print(
        "M1-AFTER-FILL "
        f"filled={len(filled_ids)} trades={len(trades_after)} orders={len(after_orders)} "
        f"v2_outcomes={sorted(outcomes)}"
    )
