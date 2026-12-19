"""Round 26 P0 repro: stranger manual forward currently forces 6 bot reactions."""
from __future__ import annotations

import random

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room


def test_repro_free_stranger_forward_forces_bot_reactions(timed_news_room):
    assert_timing_mode("timed")
    random.seed(20261219)
    h = timed_news_room("repro-forward", players={"host": 100_000.0, "alice": 100_000.0}, clock=t(0))
    # Alice authors a root version; bots are strangers (no follow/contract/subscription).
    _card, variant = h.create_material(
        actor="alice",
        at=t(0),
        symbol="BLUEGOLD",
        text="BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    # The 6 production reaction cohorts are the three retail and three
    # institution accounts; other bot:ret:N accounts are propagation-only.
    targets = [f"bot:ret:{i}" for i in range(1, 4)] + [f"bot:inst:{i}" for i in range(1, 4)]
    resp = h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor="user:alice",
        json={"variant_id": variant, "to_player_ids": targets, "request_key": "repro-forward-1"},
        headers={"Idempotency-Key": "repro-forward-1"},
        expect=200,
    )
    forward_body = resp.json()
    print("REPRO_FORWARD", forward_body.get("count"), sorted({t.get("to_user") for t in forward_body.get("targets") or []}))
    # Manual forward delay is 3-6s: advance to 6 and tick; deliveries + reaction tasks are created.
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    delivered = h.query(
        "SELECT to_player_id, delivered_at, delivery_reason FROM news_deliveries "
        "WHERE variant_id = ? AND to_player_id LIKE 'bot:%' ORDER BY to_player_id",
        (variant,),
    )
    tasks = h.reaction_tasks()
    cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    print("REPRO_DELIVERED", delivered)
    print("REPRO_TASKS", [(x["kind"], x["status"], x["due_at"], x["payload"].get("delivery_reason")) for x in tasks])
    print("REPRO_CYCLES", [(x["kind"], x["status"], x["due_at"]) for x in cycles])
    assert len(delivered) == 6
    assert tasks == []
    assert cycles, "stranger private forward must enter a receiver reading cycle"
    # Advance through reading cycles and reaction delays: bots may read at most
    # 1-3 groups per 10-30s cycle; no urgent task at delivery time.
    for at in (40, 70, 100, 130):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=200)
        print(
            "REPRO_AT",
            at,
            "tasks",
            [(x["kind"], x["status"], x["due_at"]) for x in h.reaction_tasks()],
            "cycles",
            [(x["status"], x["due_at"]) for x in h.tasks(kind="NEWS_ATTENTION_CYCLE")],
            "orders",
            len(h.bot_orders()),
        )
    print("REPRO_ORDERS", len(h.bot_orders()), [(o["account_id"], o["created_at"]) for o in h.bot_orders()])
    print("REPRO_ALICE_CASH", h.query("SELECT cash FROM accounts WHERE account_id = 'user:alice'"))
