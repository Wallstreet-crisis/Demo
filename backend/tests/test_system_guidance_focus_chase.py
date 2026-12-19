"""Trusted guidance: focus-sector market maker + dumb retail chase (real book)."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)

from market_reaction_support import (
    card,
    cohort,
    in_room,
    latest_trace,
    make_account,
    make_engine,
    make_runner,
    orders_for,
    package,
    prepare_room,
    run_tick,
    setup_market,
    t,
    trades_for,
    variant_for_card,
)
from world_template_support import world_env  # noqa: F401  (pytest fixture)

from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import market_reaction_trace as trace_service
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order


def test_focus_sector_market_maker_and_dumb_retail_chase(world_env, monkeypatch) -> None:
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)
    text = "BBB 工厂发生事故，生产线停产，供应中断。"
    guidance = {
        "id": "focus-and-chase",
        "targets": [
            {
                "role": "market_maker",
                "audience": "private",
                "decision": "focus",
                "focus_sector": "TECH",
                "spread_multiplier": 1.5,
                "size_multiplier": 0.5,
                "rounds": 1,
                "ttl_seconds": 600,
                "note": "做市商聚焦 TECH 板块并扩大价差缩量",
            },
            {
                "role": "retail",
                "cohort_id": "ret_a",
                "decision": "chase",
                "symbols": ["BBB"],
                "size_multiplier": 1.5,
                "ttl_seconds": 600,
                "note": "散户追跌 BBB",
            },
        ],
    }
    plan = {
        "plan_id": "plan:focus-chase",
        "story_key": "focus-chase",
        "steps": [
            {
                "step_id": "tip-mm",
                "version": "success",
                "channel": "private",
                "targets": {
                    "candidates": [{"source": "users", "ids": ["mm:test"]}],
                    "quota": 1,
                },
                "delivery_reason": "INTELLIGENCE:mm-focus",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            },
            {
                "step_id": "tip-retail",
                "version": "success",
                "channel": "private",
                "targets": {
                    "candidates": [{"source": "users", "ids": ["bot:ret:5"]}],
                    "quota": 1,
                },
                "delivery_reason": "INTELLIGENCE:retail-chase",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            },
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=text,
                symbols=["BBB"],
                guidance=guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="focus-chase")
    setup_market(room)
    make_account(
        room,
        "mm:test",
        cash=1_000_000.0,
        positions={"AAA": 10_000.0, "BBB": 1_000.0, "CCC": 500.0},
        owner_type="market_maker",
        news_user=True,
    )
    make_account(
        room,
        "bot:ret:5",
        cash=100_000.0,
        positions={"BBB": 50.0},
        owner_type="bot",
        news_user=True,
    )
    make_account(room, "user:buyer", cash=200_000.0)
    with in_room(room):
        # Real resting bid for the retail chase to hit at 20.0.
        submit_limit_order(
            account_id="user:buyer", symbol="BBB", side="BUY", price=20.0, quantity=100.0
        )

    runner = make_runner([cohort("ret_a", "bot:ret:5")])[2]
    _store, _news, engine = make_engine(runner=runner)
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, card_map["notice"])

    # 1) Dumb retail chase: the same visible bad news makes ret_a sell BBB (chase
    #    the visible crowd direction on the authored target symbol) and fill.
    trace_bot = latest_trace(room, account_id="bot:ret:5", variant_id=variant_id)
    assert trace_bot is not None
    assert trace_bot["guidance_id"] == "focus-and-chase"
    decision = trace_bot["judgment"]["decisions"][0]
    assert decision["symbol"] == "BBB" and decision["action"] == "SELL"
    assert decision["guidance_applied"] is True
    assert trace_bot["fills"] and any(
        f.get("sell_account_id") == "bot:ret:5" and f.get("symbol") == "BBB"
        for f in trace_bot["fills"]
    )
    assert any(
        tr["event_id"] == trace_bot["fills"][0]["event_id"]
        for tr in trades_for(room, "BBB")
    )

    # 2) Market maker focus TECH: only AAA/BBB are quoted; CCC (FINANCE) is not.
    mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
    with in_room(room):
        mm.tick_once(now=t(15), record_trace=True)
    trace_mm = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace_mm is not None
    applied = trace_mm["judgment"]["guidance_applied"]
    assert applied and applied[0]["decision"] == "focus"
    assert applied[0]["focus_symbols_resolved"] == ["AAA", "BBB"]
    quotes = {q["symbol"]: q for q in trace_mm["judgment"]["quotes"]}
    assert set(quotes) == {"AAA", "BBB"}
    assert "CCC" not in quotes
    for symbol in ("AAA", "BBB"):
        assert quotes[symbol]["effective_spread"] == pytest.approx(
            quotes[symbol]["base_spread"] * 1.5, rel=1e-6
        )
        assert quotes[symbol]["qty"] == pytest.approx(
            max(quotes[symbol]["target_position"] * 0.005, 1.0) * 0.5, rel=1e-6
        )
    mm_orders = [
        o for o in orders_for(room, "mm:test") if o["status"] != "CANCELLED"
    ]
    assert mm_orders and all(o["symbol"] in {"AAA", "BBB"} for o in mm_orders)
    assert all(o["symbol"] != "CCC" for o in mm_orders)
    assert trace_mm["extra"]["guidance"]["applied"] == [applied[0]["issuance_id"]]
