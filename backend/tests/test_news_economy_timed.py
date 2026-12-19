"""M3 production-shaped timed path in a real isolated room.

Uses time-core's ``timed_news_room`` (real RoomManager/FastAPI/SQLite/ledger/
matching, real CommonBotEmergencyRunner, no LLM): promotion acceptance enqueues
``NEWS_PROMOTION_BATCH`` tasks; the production tick runs the handler; bot
recipients get the canonical delayed reaction task and produce real orders;
suppressed batch deliveries produce neither deliveries nor reactions/orders.
"""

from __future__ import annotations

import random

import pytest

from news_time_support import t, timed_news_room  # noqa: F401
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.services import news_promotion, news_suppression, news_time

T0 = 60
BOT_DELAY = 12
FIRST_DELAY = 6
DUE_REACTION = T0 + FIRST_DELAY + BOT_DELAY
BOTS = ("bot:ret:1", "bot:ret:2", "bot:ret:3", "bot:inst:1", "bot:inst:2", "bot:inst:3")
DOWN_TEXT = "BREAKING: BLUEGOLD 战争爆发，主干线路中断，兑付暂停，市场预期恶化。"


def _register_economy_handlers() -> None:
    news_time.register_handler("NEWS_PROMOTION_BATCH", news_promotion.handle_promotion_batch_task)
    news_time.register_handler("NEWS_ECONOMY_RELEASE", news_suppression.handle_economy_release_task)


def _configure_m3(monkeypatch) -> None:
    monkeypatch.setenv("IF_NEWS_PROMOTION_PRICE_PER_DELIVERY", "5")
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MIN", str(FIRST_DELAY))
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MAX", str(FIRST_DELAY))
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCHES", "1")
    monkeypatch.setenv("IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO", "0.25")


def test_timed_promotion_delivers_bots_and_schedules_real_orders(timed_news_room, monkeypatch):
    random.seed(20261219)
    _configure_m3(monkeypatch)
    _register_economy_handlers()
    h = timed_news_room(
        "m3-bots", presence=False, players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    # Lead's production default_handlers merge must expose both M3 kinds when a
    # real runner is present; the test still registers explicitly as guarded
    # wiring for the direct queue path.
    from ifrontier.services import news_time_scheduling

    merged = news_time_scheduling.default_handlers(
        h.engine.news_tick_engine._commonbot_emergency_runner
    )
    assert "NEWS_PROMOTION_BATCH" in merged and "NEWS_ECONOMY_RELEASE" in merged
    cash_before = h.cash("user:host")
    alice_before = h.cash("user:alice")
    card_id, v1 = h.create_material(
        actor="host", at=t(T0), symbol="BLUEGOLD", text=DOWN_TEXT, direction="DOWN"
    )
    with h.env.room_scope(h.room):
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
    # Real HTTP promotion quote + accept with the host's session token.
    quote = h.env.request(
        "POST",
        "/news/economy/promotions/quote",
        room=h.room,
        actor="host",
        json={"variant_id": v1, "recipient_ids": list(BOTS)},
    ).json()
    assert quote["reserved_cents"] == 3000 and quote["price_per_delivery_cents"] == 500
    accepted = h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor="host",
        headers={"Idempotency-Key": "m3-bot-promo"},
        json={"variant_id": v1, "recipient_ids": list(BOTS), "quote_id": quote["quote_id"]},
    ).json()
    promo_id = accepted["promotion_id"]
    assert accepted["reserved_cents"] == 3000 and accepted["sent_count"] == 0

    tasks = [x for x in h.tasks(kind="NEWS_PROMOTION_BATCH") if x["correlation_id"] == promo_id]
    assert len(tasks) == 1
    assert tasks[0]["status"] == "PENDING" and tasks[0]["due_at"] == t(T0 + FIRST_DELAY).isoformat()
    # Acceptance reserved the whole budget; no delivery/reaction/order yet.
    assert h.cash("user:host") == pytest.approx(cash_before - 30.0)
    assert h.query("SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ?", (v1,))[0]["c"] == 0
    assert h.reaction_tasks(variant_id=v1) == []
    assert h.bot_orders() == []
    # Restart the whole room/server while the batch task is pending: the task,
    # reservation and HTTP idempotency record survive; replaying the accept key
    # neither reserves again nor duplicates the batch task.
    restarted = h.restart()
    assert restarted == [h.room]
    assert h.now() == t(T0)
    replay = h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor="host",
        headers={"Idempotency-Key": "m3-bot-promo"},
        json={"variant_id": v1, "recipient_ids": list(BOTS), "quote_id": quote["quote_id"]},
    )
    assert replay.headers.get("idempotent-replayed") == "true"
    assert replay.json()["promotion_id"] == promo_id
    assert h.cash("user:host") == pytest.approx(cash_before - 30.0)
    assert len([x for x in h.tasks(kind="NEWS_PROMOTION_BATCH") if x["correlation_id"] == promo_id]) == 1

    # Pausing the room freezes the pending promotion batch: even a tick at the
    # would-be due instant neither sends nor charges; resume then allows it.
    paused = h.pause()
    assert paused.get("paused") is True
    paused_tick = h.tick_at(t(T0 + FIRST_DELAY))
    assert paused_tick["time_tasks"]["paused"] is True
    assert h.query("SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ?", (v1,))[0]["c"] == 0
    assert h.cash("user:host") == pytest.approx(cash_before - 30.0)
    resumed = h.resume()
    assert resumed.get("paused") is False
    assert h.now() == t(T0)

    # Production tick at the batch due instant sends the real deliveries and
    # queues canonical delayed bot reactions (bot delay 12s -> due T0+18).
    h.set_clock(t(T0 + FIRST_DELAY))
    h.tick_at(t(T0 + FIRST_DELAY))
    deliveries = h.query(
        "SELECT to_player_id, delivered_at, delivery_reason FROM news_deliveries WHERE variant_id = ? ORDER BY to_player_id",
        (v1,),
    )
    assert [d["to_player_id"] for d in deliveries] == sorted(BOTS)
    assert all(d["delivered_at"] == t(T0 + FIRST_DELAY).isoformat() for d in deliveries)
    assert all(d["delivery_reason"] == "PAID_PROMOTION" for d in deliveries)
    receipts = h.query(
        "SELECT user_id, step_id FROM news_delivery_receipts WHERE plan_id = ? ORDER BY user_id",
        (f"econ-promo:{promo_id}",),
    )
    assert [r["user_id"] for r in receipts] == sorted(BOTS)
    with h.env.room_scope(h.room):
        final = news_promotion.get_promotion(promo_id, actor_id="user:host")
    assert final["status"] == "COMPLETED" and final["sent_count"] == 6
    assert final["spent_cents"] == 3000 and final["outlay_cents"] == 3000
    assert h.cash("user:host") == pytest.approx(cash_before - 30.0)
    reaction_tasks = h.reaction_tasks(variant_id=v1)
    delivery_tasks = [x for x in reaction_tasks if x["kind"] == "NEWS_REACTION_BOT_DELIVERY"]
    assert len(delivery_tasks) == 6
    assert {x["target_id"] for x in delivery_tasks} == set(BOTS)
    assert all(x["status"] == "PENDING" for x in delivery_tasks)
    assert all(x["due_at"] == t(DUE_REACTION).isoformat() for x in delivery_tasks)
    # No reaction has happened before its due instant.
    assert h.bot_orders() == []

    # Advance to the reaction deadline: the real bot runner produces orders.
    h.set_clock(t(DUE_REACTION))
    h.tick_at(t(DUE_REACTION))
    settled = h.wait_reaction_tasks(count=6, variant_id=v1)
    assert len(settled) == 6 and all(x["status"] == "DONE" for x in settled)
    assert all(x["result"].get("outcome") for x in settled)
    orders = h.bot_orders()
    assert orders, "expected real bot orders after the paid delivery reaction"
    assert {o["account_id"] for o in orders} <= set(BOTS)
    assert all(o["created_at"] == t(DUE_REACTION).isoformat() for o in orders)
    assert h.cash("user:host") == pytest.approx(cash_before - 30.0)  # reaction/order does not re-charge promotion
    # Replaying the tick / due processing at the same instant creates nothing new.
    order_count = len(orders)
    h.tick_at(t(DUE_REACTION))
    h.process_due_only(t(DUE_REACTION))
    assert len(h.bot_orders()) == order_count
    assert len(h.reaction_tasks(variant_id=v1)) == 6

    # Late suppression after delivery/orders cannot recall delivered copies or
    # trades/orders that already happened; only future opportunities are exposed.
    h.set_clock(t(DUE_REACTION + 1))
    h.deliver(v1, "alice", at=t(DUE_REACTION + 1), from_actor="host", reason="PRIVATE_SHARE")
    orders_snapshot = h.query(
        "SELECT order_id, account_id, symbol, side, price, quantity_remaining, status, created_at FROM orders ORDER BY rowid"
    )
    trades_snapshot = h.bot_trades()
    bot_deliveries_snapshot = h.query(
        "SELECT delivery_id, to_player_id, delivered_at FROM news_deliveries WHERE variant_id = ? ORDER BY delivery_id",
        (v1,),
    )
    late = h.env.request(
        "POST",
        "/news/economy/suppressions",
        room=h.room,
        actor="alice",
        headers={"Idempotency-Key": "m3-late-supp"},
        json={"target_variant_id": v1, "scope": "VERSION", "budget_cash": 5.0, "ttl_seconds": 60},
    ).json()
    assert late["spent_cents"] == 0 and late["reserved_cents"] == 500
    h.tick_at(t(DUE_REACTION + 1))
    assert h.query(
        "SELECT order_id, account_id, symbol, side, price, quantity_remaining, status, created_at FROM orders ORDER BY rowid"
    ) == orders_snapshot
    assert h.bot_trades() == trades_snapshot
    assert h.query(
        "SELECT delivery_id, to_player_id, delivered_at FROM news_deliveries WHERE variant_id = ? ORDER BY delivery_id",
        (v1,),
    ) == bot_deliveries_snapshot
    assert h.cash("user:alice") == pytest.approx(alice_before - 5.0)
    with h.env.room_scope(h.room):
        late_public = news_suppression.get_suppression(late["suppression_id"], actor_id="user:alice")
    assert late_public["spent_cents"] == 0 and late_public["blocked_count"] == 0
    summary = h.query(
        "SELECT account_id, cash FROM accounts WHERE account_id IN ('system:news_promo_escrow', "
        "'system:news_suppression_escrow', 'system:news_economy_revenue') ORDER BY account_id"
    )
    assert {r["account_id"]: round(float(r["cash"]), 2) for r in summary} == {
        "system:news_economy_revenue": 30.0,
        "system:news_promo_escrow": 0.0,
        # The late suppression (bought after the batch completed) is still
        # active and holds its unused 5.0 budget until expiry.
        "system:news_suppression_escrow": 5.0,
    }


def test_timed_suppressed_promotion_delivers_nothing_and_schedules_no_reaction(
    timed_news_room, monkeypatch
):
    random.seed(20261219)
    _configure_m3(monkeypatch)
    _register_economy_handlers()
    h = timed_news_room(
        "m3-supp", presence=False, players={"host": 100_000.0, "alice": 200_000.0}, clock=t(T0)
    )
    cash_before = h.cash("user:host")
    alice_before = h.cash("user:alice")
    card_id, v1 = h.create_material(
        actor="host", at=t(T0), symbol="BLUEGOLD", text=DOWN_TEXT, direction="DOWN"
    )
    # Alice receives a readable copy so she may buy exact-version suppression;
    # this private delivery is not a bot delivery and schedules no reaction.
    h.deliver(v1, "alice", at=t(T0), from_actor="host", reason="PRIVATE_SHARE")
    with h.env.room_scope(h.room):
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
    accepted = h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor="host",
        headers={"Idempotency-Key": "m3-supp-promo"},
        json={"variant_id": v1, "recipient_ids": list(BOTS)},
    ).json()
    promo_id = accepted["promotion_id"]
    # One second before the batch cutoff Alice buys exact-version suppression
    # through the real player HTTP route (token actor, no operator access).
    h.set_clock(t(T0 + FIRST_DELAY - 1))
    suppression = h.env.request(
        "POST",
        "/news/economy/suppressions",
        room=h.room,
        actor="alice",
        headers={"Idempotency-Key": "m3-supp-buy"},
        json={
            "target_variant_id": v1,
            "scope": "VERSION",
            "budget_cash": 30.0,
            "ttl_seconds": 60,
        },
    ).json()
    supp_id = suppression["suppression_id"]

    h.set_clock(t(T0 + FIRST_DELAY))
    h.tick_at(t(T0 + FIRST_DELAY))
    bot_deliveries = h.query(
        "SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ? AND to_player_id LIKE 'bot:%'",
        (v1,),
    )[0]["c"]
    assert bot_deliveries == 0
    assert h.reaction_tasks(variant_id=v1) == []
    assert h.bot_orders() == []
    with h.env.room_scope(h.room):
        final = news_promotion.get_promotion(promo_id, actor_id="user:host")
    assert final["status"] == "COMPLETED"
    assert final["sent_count"] == 0 and final["blocked_count"] == 6 and final["failed_count"] == 0
    assert final["outlay_cents"] == 750  # 6 blocked * 1.25 channel fee (25% of 5)
    assert final["refunded_cents"] == 2250
    assert h.cash("user:host") == pytest.approx(cash_before - 7.50)
    with h.env.room_scope(h.room):
        supp = news_suppression.get_suppression(supp_id, actor_id="user:alice")
    assert supp["spent_cents"] == 3000 and supp["remaining_cents"] == 0
    assert supp["blocked_count"] == 6
    assert h.cash("user:alice") == pytest.approx(alice_before - 30.0)
    # The pre-existing delivered copy to Alice is still present and untouched.
    alice_copy = h.query(
        "SELECT delivery_id, delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'alice'",
        (v1,),
    )
    assert len(alice_copy) == 1 and alice_copy[0]["delivered_at"] == t(T0).isoformat()
    # At the would-be reaction deadline there are still no reactions/orders.
    h.set_clock(t(DUE_REACTION))
    h.tick_at(t(DUE_REACTION))
    assert h.reaction_tasks(variant_id=v1) == []
    assert h.bot_orders() == []
    assert h.cash("user:host") == pytest.approx(cash_before - 7.50)
