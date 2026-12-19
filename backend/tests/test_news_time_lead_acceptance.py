"""Lead independent M1 acceptance: a delivered message must leave a real
reaction window before ordinary bots place their own orders.

This test deliberately avoids the low-level immediate ``maybe_react`` /
``react_to_delivery`` helpers.  It drives the real HTTP room (real auth,
real broadcast route, real settles), a real player limit order, the real
durable time queue and the real production bot runner; zero LLM calls.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from news_time_legacy import assert_timing_mode
from room_scenario_support import RoomTestEnv, _FAR_FUTURE, EPOCH

BOT_DELAY = 12


class _TimedRoomEnv(RoomTestEnv):
    """RoomTestEnv with the production bot adapters left enabled."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch, timing_mode="timed")

    def _install_offline_guards(self) -> None:
        # Same offline model/cache guards as RoomTestEnv, but intentionally do
        # NOT silence CommonBotEmergencyRunner: the delayed decision is the
        # behaviour under acceptance.
        from ifrontier.app import api as api_module
        from ifrontier.infra.llm.client import LlmClient

        mp = self.monkeypatch
        mp.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: None))
        mp.setattr(LlmClient, "from_env", staticmethod(lambda: None))

        async def _no_warmup(*args, **kwargs):
            return None

        mp.setattr(api_module, "_warm_player_bootstrap_data", _no_warmup)

    def _apply_pressure_control(self, room: str) -> None:
        # Silence only the random system-news / chain spawns; keep bot runner
        # and quote/session schedulers production-real.
        from ifrontier.app import room_engine

        engine = room_engine.room_manager.get_room_engine(room)
        news_engine = getattr(engine, "news_tick_engine", None)
        if news_engine is not None:
            news_engine._small_news_interval_seconds = 10**12
            news_engine._chain_interval_seconds = 10**12
            news_engine._last_small_news_at = _FAR_FUTURE
            news_engine._last_chain_at = _FAR_FUTURE


@pytest.fixture
def timed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _TimedRoomEnv:
    for key, value in {
        "IF_NEWS_BOT_REACTION_DELAY_MIN": str(BOT_DELAY),
        "IF_NEWS_BOT_REACTION_DELAY_MAX": str(BOT_DELAY),
        "IF_NEWS_BOT_SLOW_REACTION_DELAY_MIN": str(BOT_DELAY),
        "IF_NEWS_BOT_SLOW_REACTION_DELAY_MAX": str(BOT_DELAY),
        "IF_NEWS_MM_GUIDANCE_DELAY_MIN": "10",
        "IF_NEWS_MM_GUIDANCE_DELAY_MAX": "10",
        "IF_NEWS_TRANSFER_DELAY_MIN": "3",
        "IF_NEWS_TRANSFER_DELAY_MAX": "3",
        "IF_NEWS_NATURAL_FORWARD_DELAY_MIN": "20",
        "IF_NEWS_NATURAL_FORWARD_DELAY_MAX": "20",
        "IF_NEWS_REACTION_EXPIRY_SECONDS": "0",
    }.items():
        monkeypatch.setenv(key, value)
    env = _TimedRoomEnv(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.teardown()


def _create_and_broadcast(env: _TimedRoomEnv, room: str, t0) -> tuple[str, str]:
    # Scenario preparation uses the production service entry (same entry the
    # GM/author routes call); the broadcast itself goes through the real HTTP
    # route so the production reaction scheduling path is exercised.
    engine = env.engine(room)
    with env.room_scope(room):
        card_id, _card_event = engine.news_service.create_card(
            kind="MAJOR_EVENT",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"direction": "UP", "impact_map": {"BLUEGOLD": "UP"}},
            symbols=["BLUEGOLD"],
            tags=[],
            actor_id="host",
            now=t0,
        )
        variant_id, _variant_event = engine.news_service.emit_variant(
            card_id=card_id,
            author_id="host",
            text="BREAKING: BLUEGOLD 主干线路恢复，市场预期改善。",
            visible_claim={"impact_map": {"BLUEGOLD": "UP"}},
            now=t0,
        )
    env.request(
        "POST",
        "/news/broadcast",
        admin=True,
        room=room,
        actor="user:host",
        json={
            "variant_id": variant_id,
            "actor_id": "host",
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
            "limit_users": 5000,
        },
    )
    return card_id, variant_id


def test_delivered_broadcast_leaves_real_human_reaction_window(timed_env: _TimedRoomEnv) -> None:
    env = timed_env
    assert_timing_mode("timed")
    room = env.create_room(tag="lead-m1", presence=False)
    env.setup_players(room, {"host": 100_000.0, "alice": 100_000.0})
    t0 = EPOCH + timedelta(seconds=60)
    env.set_clock(room, t0)

    _card_id, variant_id = _create_and_broadcast(env, room, t0)

    # The real human acts immediately after the delivery; no artificial wait.
    order_resp = env.request(
        "POST",
        "/orders/limit",
        room=room,
        actor="user:alice",
        json={
            "player_id": "alice",
            "symbol": "BLUEGOLD",
            "side": "BUY",
            "price": 1.0,
            "quantity": 1.0,
        },
    )
    human_order_id = order_resp.json()["order_id"]

    # No bot may have acted in the same instant as the delivery.
    bot_orders_before = env.query(
        room,
        "SELECT order_id, account_id, created_at FROM orders "
        "WHERE account_id LIKE 'bot:%' ORDER BY rowid ASC",
    )
    assert bot_orders_before == [], (
        "bots placed orders in the same instant as delivery: "
        f"{bot_orders_before[:3]}"
    )
    delivered = env.query(
        room,
        "SELECT to_player_id, delivered_at FROM news_deliveries "
        "WHERE variant_id = ? AND to_player_id LIKE 'bot:%' ORDER BY rowid ASC",
        (variant_id,),
    )
    assert delivered, "broadcast did not deliver to bot accounts"
    assert all(row["delivered_at"] == t0.isoformat() for row in delivered)
    human_order = env.query(
        room,
        "SELECT order_id, account_id, side, price, status, created_at "
        "FROM orders WHERE order_id = ?",
        (human_order_id,),
    )
    assert human_order and human_order[0]["account_id"] == "user:alice"
    assert human_order[0]["created_at"] == t0.isoformat()
    human_created_at = human_order[0]["created_at"]

    # Advance the room clock to the first allowed bot decision instant and run
    # the production tick (the durable queue schedules the judgments).
    target = t0 + timedelta(seconds=BOT_DELAY)
    env.set_clock(room, target)
    engine = env.engine(room)

    async def _tick_once():
        from ifrontier.infra.sqlite.db import room_id_var

        token = room_id_var.set(room)
        try:
            return await engine.news_tick_engine.tick(now=target)
        finally:
            room_id_var.reset(token)

    env._portal_call(_tick_once)

    bot_orders = env.query(
        room,
        "SELECT order_id, account_id, side, price, status, created_at FROM orders "
        "WHERE account_id LIKE 'bot:%' ORDER BY rowid ASC",
    )
    assert bot_orders, "ordinary bots did not react to the delivered broadcast"
    assert all(row["created_at"] >= target.isoformat() for row in bot_orders), (
        "bot orders occurred before the reaction deadline: "
        f"{[(r['account_id'], r['created_at']) for r in bot_orders[:3]]}"
    )
    assert all(row["created_at"] > human_created_at for row in bot_orders)

    # And the queue records the delayed tasks as completed exactly once.
    tasks = env.query(
        room,
        "SELECT kind, status, due_at, completed_at FROM news_time_tasks "
        "WHERE kind LIKE 'NEWS_REACTION_BOT%' ORDER BY rowid ASC",
    )
    assert tasks
    assert all(task["status"] == "DONE" for task in tasks), tasks
    assert all(task["due_at"] == target.isoformat() for task in tasks), tasks
    print(
        "M1-LEAD "
        f"delivered_bots={len(delivered)} human_order={human_created_at} "
        f"bot_orders={len(bot_orders)} bot_order_times={sorted({r['created_at'] for r in bot_orders})} "
        f"tasks={len(tasks)} due={tasks[0]['due_at']} statuses={sorted({t['status'] for t in tasks})}"
    )
