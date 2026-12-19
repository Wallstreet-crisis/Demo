"""Lead adversarial audit for design 28 (independent audit agent quota was
unavailable this round; these are adversarial acceptance probes, not a
substitute for an external reviewer).

Focus: free public never reaches bots; many sources share one bounded attention
cycle; private manual sharing survives suppression while paid promotion is
blocked and still pays the disclosed blocked-channel fee.
"""
from __future__ import annotations

import random

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room

from ifrontier.services import news_promotion, news_suppression, news_time

BOT = "bot:ret:1"
DOWN = "BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。"


def _forward(h, variant: str, targets, key: str):
    return h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "to_player_ids": list(targets), "request_key": key},
    ).json()


def test_free_public_repeated_keys_never_create_receipts_cycles_or_bot_orders(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room("audit-public", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _card, variant = h.create_material(actor="alice", at=t(0), symbol="BLUEGOLD", text=DOWN, direction="DOWN")
    for i in range(5):
        resp = h.env.request(
            "POST",
            "/news/broadcast",
            room=h.room,
            actor="user:alice",
            headers={"Idempotency-Key": f"audit-public-{i}"},
            json={
                "variant_id": variant,
                "actor_id": "user:alice",
                "channel": "GLOBAL_MANDATORY",
                "visibility_level": "NORMAL",
                "limit_users": 5000,
            },
        )
        assert resp.status_code == 200 and resp.json()["delivered"] == 0
    for at in (6, 16, 40, 70):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=400)
    assert h.query("SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ?", (variant,))[0]["c"] == 0
    assert h.query("SELECT COUNT(*) AS c FROM news_receipt_ledger WHERE variant_id = ?", (variant,))[0]["c"] == 0
    assert h.tasks(kind="NEWS_ATTENTION_CYCLE") == []
    assert h.reaction_tasks() == []
    assert h.bot_orders() == []
    # Public listing exists for active lookup, without inbox/broadcast push.
    assert h.query(
        "SELECT COUNT(*) AS c FROM events WHERE event_type IN ('news.listed','EventType.NEWS_LISTED') "
        "AND json_extract(payload_json, '$.variant_id') = ?",
        (variant,),
    )[0]["c"] >= 1


def test_many_different_stranger_sources_share_one_bounded_cycle(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_GROUPS_MIN", "1")
    monkeypatch.setenv("IF_NEWS_ATTENTION_GROUPS_MAX", "3")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room("audit-many", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    variants = []
    for i in range(10):
        _card, variant = h.create_material(
            actor="alice",
            at=t(0),
            symbol="BLUEGOLD",
            text=f"BREAKING {i}: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
            direction="DOWN",
        )
        variants.append(variant)
        _forward(h, variant, [BOT], f"audit-many-{i}")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=400)
    assert h.reaction_tasks() == [], "no urgent reaction at delivery instant"
    cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    assert len(cycles) == 1, "10 sources must share one receiver cycle, not 10 cycles"
    h.set_clock(t(16))
    h.tick_at(t(16), limit=400)
    first = [c for c in h.tasks(kind="NEWS_ATTENTION_CYCLE") if c["status"] == "DONE"][0]
    read = first["result"]["read_variants"]
    assert len(read) == 3, "cycle must read at most groups_max=3 sources"
    assert first["result"]["remaining_candidates"] == 7
    assert len(h.reaction_tasks()) == 3
    # Sender paid zero; attention limitation, not price, caps reach per cycle.
    assert h.cash("user:alice") == pytest.approx(100_000.0)


def test_private_manual_forward_survives_suppression_but_paid_promotion_is_blocked(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_PROMOTION_PRICE_PER_DELIVERY", "5")
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MIN", "6")
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MAX", "6")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCHES", "1")
    monkeypatch.setenv("IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO", "0.25")
    random.seed(20261219)
    news_time.register_handler("NEWS_PROMOTION_BATCH", news_promotion.handle_promotion_batch_task)
    news_time.register_handler("NEWS_ECONOMY_RELEASE", news_suppression.handle_economy_release_task)
    h = timed_news_room(
        "audit-suppress",
        players={"alice": 100_000.0, "bob": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    from ifrontier.infra.sqlite import news_economy as econ_db

    with h.env.room_scope(h.room):
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
    card, variant = h.create_material(actor="alice", at=t(0), symbol="BLUEGOLD", text=DOWN, direction="DOWN")
    # Bob reads the source legitimately, then suppresses the SOURCE scope.
    h.deliver(variant, "bob", at=t(0), from_actor="alice", reason="PRIVATE_SHARE")
    quote = h.env.request(
        "POST",
        "/news/economy/suppressions/quote",
        room=h.room,
        actor="user:bob",
        json={"buyer_id": "user:bob", "scope": "SOURCE", "source_group": card, "budget_cash": 65.0},
    ).json()
    sup = h.env.request(
        "POST",
        "/news/economy/suppressions",
        room=h.room,
        actor="user:bob",
        headers={"Idempotency-Key": "audit-suppress-accept"},
        json={
            "buyer_id": "user:bob",
            "scope": "SOURCE",
            "source_group": card,
            "budget_cash": 65.0,
            "quote_id": quote["quote_id"],
        },
    ).json()
    assert sup.get("suppression_id")
    cash_before = h.cash("user:alice")
    # Private manual sharing is NOT a suppressible channel: it still delivers
    # to the bot's inbox (and enters its bounded reading cycle).
    _forward(h, variant, [BOT], "audit-private-not-suppressible")
    # Paid promotion of the same source is blocked by the suppression, but the
    # attacker still pays the disclosed 25% blocked-channel fee (1.25).
    promo_quote = h.env.request(
        "POST",
        "/news/economy/promotions/quote",
        room=h.room,
        actor="user:alice",
        json={"variant_id": variant, "recipient_ids": [BOT]},
    ).json()
    h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": "audit-paid-blocked"},
        json={"variant_id": variant, "recipient_ids": [BOT], "quote_id": promo_quote["quote_id"]},
    )
    for at in (6, 16, 40, 70):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=500)
    deliveries = h.query(
        "SELECT delivery_reason FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
        (variant, BOT),
    )
    reasons = [r["delivery_reason"] for r in deliveries]
    assert reasons.count("MANUAL_FORWARD") == 1, reasons
    assert "PAID_PROMOTION" not in reasons, reasons
    assert h.cash("user:alice") == pytest.approx(cash_before - 1.25)
    # Suppression blocked the paid promotion and the usage is auditable.
    row = h.query("SELECT spent_cents FROM news_economy_suppressions WHERE suppression_id = ?", (sup["suppression_id"],))[0]
    assert row["spent_cents"] == 500


def test_old_free_propagate_reaches_only_followers_not_all_bots(timed_news_room, monkeypatch):
    """Legacy `/news/propagate` without spend_cash must not be a free full-server
    broadcast: no followers -> 0 deliveries; followers -> only those accounts."""
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room(
        "audit-old-free", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0)
    )
    _card, variant = h.create_material(actor="alice", at=t(0), symbol="BLUEGOLD", text=DOWN, direction="DOWN")
    with h.env.room_scope(h.room):
        from ifrontier.infra.sqlite import news as news_db

        for bot in ("bot:ret:1", "bot:ret:2", "bot:ret:3"):
            news_db.create_user(bot)
    # No followers yet: legacy free propagate delivers to nobody (not all bots).
    no_follow = h.env.request(
        "POST",
        "/news/propagate",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": "audit-old-free-none"},
        json={"variant_id": variant, "from_actor_id": "alice", "limit": 50, "request_id": "audit-old-free-none"},
    ).json()
    assert no_follow["delivered"] == 0
    for at in (6, 16, 40, 70):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=400)
    assert h.query("SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ?", (variant,))[0]["c"] == 0
    assert h.reaction_tasks() == []
    assert h.bot_orders() == []

    # One follower: free propagate reaches only that account, not the other bots.
    with h.env.room_scope(h.room):
        news_db.follow("bot:ret:2", "user:alice")
        # Legacy `/news/propagate` resolves the request's short actor id
        # ("alice") in some paths; record the same followee alias too.
        news_db.follow("bot:ret:2", "alice")
    h.set_clock(t(100))
    followed = h.env.request(
        "POST",
        "/news/propagate",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": "audit-old-free-one"},
        json={"variant_id": variant, "from_actor_id": "alice", "limit": 50, "request_id": "audit-old-free-one"},
    ).json()
    assert followed["delivered"] == 1
    for at in (106, 120, 160, 200):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=500)
    recipients = [
        row["to_player_id"]
        for row in h.query("SELECT to_player_id FROM news_deliveries WHERE variant_id = ?", (variant,))
    ]
    assert recipients == ["bot:ret:2"], f"unexpected free-propagate recipients: {recipients}"
    assert h.reaction_tasks()
    assert len(h.reaction_tasks()) == 1
