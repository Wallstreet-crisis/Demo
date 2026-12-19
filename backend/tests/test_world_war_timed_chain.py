"""Design 28 M5 probe: world-war chain through real room/time-core ticks.

Uses the existing formal-room package/store helpers (real Studio template,
real black-market purchase, real inventory consume, real world hook and
production tick engine), but drives the room clock explicitly (timed mode,
empty room) instead of waiting on wall-clock background timers.
"""
from __future__ import annotations

import json
from datetime import timedelta
from uuid import uuid4

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import NewsTimeHarness, TimedRoomEnv
from test_world_war_formal_room_closure import (
    _consume,
    _count,
    _get_catalog_and_buy,
    _one,
    _setup_formal_room,
)
from world_template_support import EPOCH

from ifrontier.services import news_time


def test_timed_world_war_fact_to_bot_orders(tmp_path, monkeypatch):
    env = TimedRoomEnv(tmp_path, monkeypatch)
    try:
        # Importing the legacy formal-room helpers above calls
        # ensure_default_legacy_timing() at module import; constructing the
        # TimedRoomEnv re-pins the real timed mode for this isolated test.
        assert_timing_mode("timed")
        setup = _setup_formal_room(env)
        room = setup["room"]
        h = NewsTimeHarness(env, room)
        h.set_clock(EPOCH + timedelta(seconds=50))
        bought = _get_catalog_and_buy(env, room)
        alpha = bought["world-war authorization alpha"]
        beta = bought["world-war authorization beta"]
        gamma = bought["world-war authorization gamma"]
        delta = bought["world-war authorization delta"]

        # Alice's bearish expression is a resting SELL limit far above market
        # (shorting is unsupported); seed the initial holding as a fixture and
        # place the real order before the war.  It must stay OPEN/unfilled even
        # though the war turns the market into sellers.
        with env.room_scope(room):
            from ifrontier.infra.sqlite.db import get_connection

            conn = get_connection()
            with conn:
                conn.execute(
                    "INSERT INTO positions(account_id, symbol, quantity) VALUES ('user:alice', 'NEURALINK', 300.0) "
                    "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity"
                )
        resting = env.request(
            "POST",
            "/orders/limit",
            room=room,
            actor="user:alice",
            expect=200,
            json={"player_id": "alice", "symbol": "NEURALINK", "side": "SELL", "price": 1000.0, "quantity": 300.0},
        ).json()["order_id"]
        assert _one(room, "SELECT status FROM orders WHERE order_id = ?", (resting,)) == {"status": "OPEN"}

        # Consume the first authorization at real clock t=50: fact, plot,
        # publication and authored scenario card are committed; reactions and
        # delivery plans are durable delayed tasks in timed mode.
        consumed = _consume(env, room, alpha["instance_id"], key=f"timed-war1-{uuid4().hex[:8]}").json()
        effect = consumed["world_effect"]
        assert effect["status"] == "EXECUTED" and effect["simulated"] is False
        assert effect["occurred_fact_key"] == "world:war:1:began"
        assert effect["plot_instance_id"] == "world-war#1"
        assert effect["publication"]["status"] == "PUBLISHED"
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began' AND status='OCCURRED'",
        ) == 1
        assert _one(room, "SELECT sequence FROM world_plot_instances WHERE instance_id='world-war#1'") == {"sequence": 1}
        # A no-bot-reaction-yet guarantee: the direct report does not itself own
        # the economic reaction (authored card + guidance do); nothing has
        # traded before the card's due tick.
        assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0

        # Drive the real clock through war-card delivery (+60) and delayed
        # bot/MM judgment (+90); time-core processes all due work.
        for at in (60, 90):
            h.set_clock(EPOCH + timedelta(seconds=at))
            h.tick_at(EPOCH + timedelta(seconds=at), limit=800)

        war1_variant = _one(
            room,
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1",
            (setup["war1_card_id"],),
        )
        assert war1_variant is not None
        vid = war1_variant["variant_id"]
        deliveries = _count(
            room,
            "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ?",
            (vid,),
        )
        assert deliveries >= 6, f"war card delivered to {deliveries} recipients"
        traces = _count(
            room,
            "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE variant_id = ? AND role='trader'",
            (vid,),
        )
        assert traces >= 1, "delayed bot judgment ran on the authored war card"
        orders = _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'")
        assert orders >= 1, "bot judgment produced a real order (not a fake receipt)"
        assert _one(room, "SELECT status, quantity_remaining FROM orders WHERE order_id = ?", (resting,)) == {
            "status": "OPEN",
            "quantity_remaining": 300.0,
        }, "the pre-war resting sell must remain unfilled under the war sell pressure"
        assert _one(room, "SELECT quantity FROM positions WHERE account_id='user:alice' AND symbol='NEURALINK'") == {
            "quantity": 300.0
        }
        # War history exists and a second war is a distinct occurrence; a
        # destroyed/voided authorization creates no fact.
        destroyed = env.request(
            "POST",
            f"/news/inventory/{delta['instance_id']}/destroy",
            room=room,
            actor="user:alice",
            expect=200,
            json={"reason": "timed anti-war", "request_key": f"timed-destroy-{uuid4().hex[:8]}"},
        ).json()
        assert destroyed["status"] == "DESTROYED"
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began'") == 1
        # Consuming the second purchased authorization at t=150 (after the
        # first war's reactions, before the second card's deadline) creates an
        # independent second occurrence (not blocked by a global lock).
        h.set_clock(EPOCH + timedelta(seconds=150))
        consumed2 = _consume(env, room, beta["instance_id"], key=f"timed-war2-{uuid4().hex[:8]}").json()
        effect2 = consumed2["world_effect"]
        assert effect2["occurred_fact_key"] != effect["occurred_fact_key"]
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key = ? AND status='OCCURRED'",
            (effect2["occurred_fact_key"],),
        ) == 1
        for at in (160, 200, 210, 240, 270, 300):
            h.set_clock(EPOCH + timedelta(seconds=at))
            h.tick_at(EPOCH + timedelta(seconds=at), limit=800)
        war2_variant = _one(
            room,
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1",
            (setup["war2_card_id"],),
        )
        assert war2_variant is not None
        # Second war card also reaches the bot cohorts and produces delayed
        # traces/orders through the same real path.
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ?",
            (war2_variant["variant_id"],),
        ) >= 6
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE variant_id = ? AND role='trader'",
            (war2_variant["variant_id"],),
        ) >= 1
        # Consuming the same instance again is rejected idempotently (no second
        # fact, no negative holdings, no duplicate order).
        again = _consume(env, room, alpha["instance_id"], key=f"timed-war1-replay-{uuid4().hex[:8]}", expect=409)
        assert again.status_code == 409
    finally:
        env.teardown()


def test_timed_fake_war_news_old_war_rerun_and_voided_card_create_no_new_facts(tmp_path, monkeypatch):
    """M5 residuals: a fake WORLD_EVENT headline and re-pushing old war news
    must not create world facts; a destroyed authorization cannot be consumed."""
    env = TimedRoomEnv(tmp_path, monkeypatch)
    try:
        assert_timing_mode("timed")
        setup = _setup_formal_room(env)
        room = setup["room"]
        h = NewsTimeHarness(env, room)
        h.set_clock(EPOCH)

        # 1) Fake war headline (ordinary news content, no world action/consume).
        _fc, fake_variant = h.create_material(
            actor="alice",
            at=EPOCH,
            symbol="NEURALINK",
            kind="WORLD_EVENT",
            text="突发：世界大战爆发，NEURALINK 供应链中断，市场进入紧急状态。",
            direction="DOWN",
        )
        h.http_broadcast(fake_variant, actor="user:alice")
        for at in (0, 10):
            h.set_clock(EPOCH + timedelta(seconds=at))
            h.tick_at(EPOCH + timedelta(seconds=at), limit=800)
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records") == 0
        assert _count(room, "SELECT COUNT(*) AS n FROM world_plot_instances") == 0
        assert _count(room, "SELECT COUNT(*) AS n FROM world_plot_candidates WHERE outcome='READY'") == 0

        # 2) A real authorization consumed at t=10 creates exactly one fact.
        bought = _get_catalog_and_buy(env, room)
        alpha = bought["world-war authorization alpha"]
        delta = bought["world-war authorization delta"]
        h.set_clock(EPOCH + timedelta(seconds=10))
        effect = _consume(env, room, alpha["instance_id"], key=f"timed-fake-war1-{uuid4().hex[:8]}").json()["world_effect"]
        assert effect["occurred_fact_key"] == "world:war:1:began"
        for at in (30, 60, 90):
            h.set_clock(EPOCH + timedelta(seconds=at))
            h.tick_at(EPOCH + timedelta(seconds=at), limit=800)
        # The fake headline can still cause ordinary market *attention*
        # (traces/orders), but it must not create world history; the real fact
        # comes from the consumed authorization, not from the headline.
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE variant_id = ? AND role='trader'",
            (fake_variant,),
        ) >= 1, "fake war headline should be judged as market news and confined to market"
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began'") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE status='OCCURRED'") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM world_plot_instances") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
        # 3) Re-broadcast the old war-like headline later: history must not gain
        # a second fact/instance/action, even though the old material may be
        # delivered/read again.
        h.set_clock(EPOCH + timedelta(seconds=100))
        h.http_broadcast(fake_variant, actor="user:alice")
        for at in (100, 130, 200):
            h.set_clock(EPOCH + timedelta(seconds=at))
            h.tick_at(EPOCH + timedelta(seconds=at), limit=800)
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE status='OCCURRED'") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM world_plot_instances") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
        assert _count(
            room,
            "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began'",
        ) == 1

        # 4) Destroyed authorization is void: consume must fail and add nothing.
        destroyed = env.request(
            "POST",
            f"/news/inventory/{delta['instance_id']}/destroy",
            room=room,
            actor="user:alice",
            expect=200,
            json={"reason": "timed void", "request_key": f"timed-void-{uuid4().hex[:8]}"},
        ).json()
        assert destroyed["status"] == "DESTROYED"
        denied = _consume(env, room, delta["instance_id"], key=f"timed-void-consume-{uuid4().hex[:8]}", expect=409)
        assert denied.status_code == 409
        assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE status='OCCURRED'") == 1
        assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    finally:
        env.teardown()
